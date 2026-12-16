"""The `check` job: gate the commit, then say which later jobs it needs.

It holds a read token, `security-events: write`, `actions: write` and the runner's
container socket, and no secret. That is the one level a pull request may run, so
the repo's own code reaches it only through the launcher's nested containers.

It does four things, in this order, because a failed check still prints its plan
(nothing acts on it: every later job also needs `check` to have succeeded):

1. Work out the plan and write it to `$GITHUB_OUTPUT` as `result` (the schema is in
   `_core.plan`). It is a plan, never an authority: `write` and `image` re-derive
   what they act on.
2. Run the gates (pull_request, push, dispatch): the launcher's `ci`, which is the
   fleet's `sdlc ci` -- ruff, mypy, pytest, semgrep, pip-audit, CodeQL, the
   constitution validator, and the container build, smoke and scan for an image repo.
   The secret scan diffs against a base commit this job fetches (`diff_base`).
   Then Gourmand (`review`), which `sdlc ci` leaves out and this job runs beside it.
3. Scan for code scanning on a default-branch push and the weekly run: `sdlc sarif`
   reruns CodeQL and semgrep with an output directory mounted, and this job uploads
   what they wrote (see `scan`).
4. Every scheduled run audits dependencies, and the weekly one keeps the schedule alive.

One build per release: the plan says `image` on the release merge, and on the weekly
or parent rebuild only of a commit a release tagged: the head when a tag names it,
else the newest release tag's commit, planned as `rebuild` (sdlc_jobs/_tagged.py), so
unreleased code is never published. A `promote_tag` dispatch plans it for that tag's commit, which
this job gates in place of the default branch's head (sdlc_jobs/_tagged.py). A pull
request runs the container gates only when it changes a Containerfile or a lockfile
(IMAGE_INPUTS); its other changes wait for the release build. A default-branch push
whose tree is the tree its merged pull request's newest `check` passed on, as that
check recorded it (`record_tested`), runs no gates: they already judged these exact
bytes. Nor does a `version` dispatch on such a head, the
release cut. The App's release pull request whose tree is exactly `release_edits` on
such a commit (`_prs.release_of`) runs only the version and changelog checks: the
release's own edits are what they judge, and the gates judged the rest.

An exit that is not a verdict (the launcher's 2 or 3, an unreadable digest, an API
that refused) is a 2. A 3 is "CI will judge it", and here we are CI.
"""

from __future__ import annotations

import base64
import gzip
import json
import re
import shutil
import subprocess
import tempfile
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

from sdlc_jobs import _bootstrap, _bump, _tagged, pages
from sdlc_jobs._core import (
    BOOT_JOB,
    CANNOT_RUN,
    CLEAN,
    FOUND,
    ITEM,
    SEMVER,
    SOCKET,
    Image,
    Tools,
    api,
    build_arg_map,
    call,
    cannot,
    fetch_tree,
    final_base,
    host_mount,
    image_settings,
    images,
    logical_lines,
    must,
    parse_includes,
    pr_build_paths,
    release_tags_here,
    set_output,
    step,
    tool_sdlc,
    workspace,
)
from sdlc_jobs._prs import CHECK_JOB as REQUIRED_CHECK
from sdlc_jobs._prs import (
    TREE,
    merged_pull,
    newest_job,
    pulls_of,
    release_of,
    tested_by,
    tested_line,
    tree_of,
)
from sdlc_jobs._tools import git_env, safe_directory

SDLC = "sdlc"  # this image's own in-image half, found on PATH
ACCEPTED = 202
FORBIDDEN = 403
NOT_FOUND = 404
WEEKLY = "17 6 * * 1"
POLL = "47 */6 * * *"
# The events ci.yml's `check` job runs on (its `if:`); anything else is not this job's.
EVENTS = ("pull_request", "push", "schedule", "workflow_dispatch")
# A job's outputs are capped at 1 MiB; the plan stays well under it.
PLAN_LIMIT = 900_000
RELEASE_REF = "ashigaru/release-"
CHANGELOG = "CHANGELOG.md"
CONTAINER_GATES = (
    "container-build",
    "container-build-images",
    "container-smoke",
    "container-scan",
    "bootc-lint",
)
# The push verdict `sdlc ci` leaves out (its CI_EXCLUDES) that this job renders itself.
# Gourmand reads the tree and needs no secret and no model, so after the cutover deleted
# every repo's gourmand.yml this is where it runs (#177). Gatehouse, the other
# exclusion, is `ai` and `gate`'s.
REVIEW = "gourmand"
# A pull request that changes one of these builds the image as a test (never pushed).
IMAGE_INPUTS = re.compile(
    r"(^|/)(Containerfile|Dockerfile)(\.[^/]*)?$|(^|/)\.(container|docker)ignore$"
    r"|(^|/)(uv\.lock|poetry\.lock|Pipfile\.lock|package-lock\.json|Cargo\.lock|go\.sum)$"
    r"|(^|/)requirements[^/]*\.txt$"
)
# A Containerfile name `version_refused` reads: nothing a workflow command could parse.
_PLAIN_CONTAINERFILE = re.compile(r"Containerfile[\w.-]*")
PR_FILES_PAGES = 30  # GitHub lists at most 3,000 files of a pull request
PER_PAGE = 100
OK = 200
# The line `sdlc pip-audit -- --report` prints its JSON report on; the same in `sdlc`.
AUDIT_REPORT = "SDLC-AUDIT-REPORT "
BASE_LABEL = "org.opencontainers.image.base.digest"  # what the image job stamps on a build
# What `sdlc sarif` leaves in its output directory, as code-scanning category -> file.
# check -> (code-scanning category, the file `sdlc sarif` writes for it)
SARIF_FILES = {
    "codeql": ("/language:python", "codeql-results.sarif"),
    "semgrep": ("semgrep", "semgrep.sarif"),
}
SARIF_PLANNED = "planned"  # the planner's list of the checks the scan ran
# The one refusal that is not a failure: code scanning is not offered here at all
# (a private repo without Advanced Security). Anything else refused is.
NO_CODE_SCANNING = re.compile(
    r"(Advanced|Code) Security must be enabled|code scanning is not enabled", re.IGNORECASE
)
SARIF_DIR = "sdlc-sarif"  # under RUNNER_TEMP, which the runner's engine can mount
SARIF_LIMIT = 10_000_000  # bytes, gzipped: GitHub refuses a larger upload
# Where each event names the commit `secret-scan` diffs against (`diff_base`).
BASE_OF: dict[str, Callable[[dict], str | None]] = {
    "pull_request": lambda e: ((e.get("pull_request") or {}).get("base") or {}).get("sha"),
    "push": lambda e: e.get("before"),
}


def run(event_name: str, event: dict, env: Mapping[str, str], tools: Tools) -> int:
    """Gate this commit and write the plan; the gates' verdict is the exit code.

    `event_name` and `event` are the workflow's: a push to the default branch
    (named in `event`) may plan an image and a release, a schedule's cron the
    weekly audit or the parent poll. `env` is the job's environment
    (GITHUB_*, GITHUB_OUTPUT for the plan). `tools` runs podman, skopeo and the
    GitHub API (a fake in the suites). 0 clean, 1 a gate found something, and
    CannotRunError, exit 2, when a gate or the plan could not be made.
    """
    if event_name not in EVENTS:
        cannot(f"check runs on {', '.join(EVENTS)}, not {event_name!r}")
    env = _tagged.pinned(event_name, event, env, tools, planned=False)
    tag = _tagged.requested(event_name, event)
    root = workspace(env)
    repo = env.get("GITHUB_REPOSITORY", "")
    fetch_tree(tools, env, root, repo)
    default_push = event_name == "push" and env.get("GITHUB_REF") == (
        f"refs/heads/{(event.get('repository') or {}).get('default_branch', '')}"
    )
    cron = event.get("schedule") if event_name == "schedule" else None
    bare = is_bare_dispatch(event_name, event, env) and tag is None
    made = make_plan(tools, env, root, default_push, cron)
    made |= tag_plan(env, root, repo, tag)
    made["pages"] = pages_plan(tools, env, root, now=default_push or bare, cron=cron)
    set_output(env, "result", fit(made))
    if event_name == "workflow_dispatch" and dispatch_refused(tools, env, event, root, tag):
        return FOUND

    if event_name == "schedule":
        # The weekly run rescans what is already on the default branch: new queries
        # and new semgrep rules find old code, which no pull request will revisit.
        return scan(tools, env, root, repo, strict=True) if made["weekly"] else CLEAN
    # A pull request checked before a release and merged after it can land an entry
    # under the released section; its own check never saw that tree. The push asks
    # the release's question at once, gated or not, so main turns red now and not
    # at the next release dispatch (a2254).
    landed = default_push and since_release_refrozen(tools, env, root)
    if default_push and gated_on_pr(tools, env, repo):
        # The pull request's gates judged this tree; the scan only keeps the Security
        # tab current, so nothing it says, a 2 included, holds the release (see `rescan`).
        rescan(tools, env, root, repo)
        if landed:
            failed_tail(root, [], ["changelog"])
        return FOUND if landed else CLEAN
    if is_release_dispatch(event_name, event, env, tag) and gated_on_pr(tools, env, repo):
        # `dispatch_refused` already asked the release's own questions of this tree.
        return CLEAN
    reused, skip, unchanged = pr_gates(tools, env, root, event_name, event)
    base = diff_base(tools, env, root, event_name, event)
    frozen = landed or (
        event_name == "pull_request"
        and frozen_refusal(pr_refrozen(tools, env, root, base), "this pull request")
    )
    head_ref = str(((event.get("pull_request") or {}).get("head") or {}).get("ref") or "")
    releasing = head_ref.startswith((RELEASE_REF, "chore/release-"))
    frozen = (event_name == "pull_request" and fragments_refused(root, releasing)) or frozen
    drifted = event_name == "pull_request" and version_refused(root)
    stale = event_name in ("pull_request", "push") and not reused and bootstrap_refused(root)
    gate_rc = review_rc = CLEAN
    if not reused:
        # The extra images this pull request left alone: container-build-images skips them.
        genv = {**env, "SDLC_SKIP_IMAGES": ",".join(unchanged)} if unchanged else env
        gate_rc = gates(tools, genv, root, skip=skip, base=base)
        review_rc = review(tools, env, root)
    rc = max(gate_rc, review_rc)
    if frozen or drifted or stale:
        rc = max(rc, FOUND)
    if default_push:
        rescan(tools, env, root, repo)
    failed_tail(
        root,
        [c for c, r in (("ci", gate_rc), (REVIEW, review_rc)) if r != CLEAN],
        [
            w
            for w, hit in (("changelog", frozen), ("version", drifted), ("bootstrap", stale))
            if hit
        ],
    )
    return rc


def git_dir(root: Path) -> Path:
    """Where `git rev-parse --git-path` resolves in `root`: a linked worktree's `.git` is a file."""
    dot = root / ".git"
    if dot.is_file():
        line = dot.read_text(encoding="utf-8", errors="replace").strip()
        if line.startswith("gitdir:"):
            return root / line.removeprefix("gitdir:").strip()
    return dot


def failed_tail(root: Path, commands: Sequence[str], refusals: Sequence[str]) -> None:
    """What failed, again, as this job's last lines.

    `sdlc` ends a failing run with each failed check and its last lines of output,
    but Gourmand and the rescan print after the gates, so on a long run that is far
    from the end of this log -- and a reader handed only the tail (an agent's
    failed-job log tool, a view cut short) never sees it. The launcher keeps the
    summary beside its record, <git-dir>/sdlc/last-<command>.failed, and a run
    that passed removes it, so each failed command's is printed here once more.
    `refusals` are this job's own (changelog, version, bootstrap), whose
    `::error::` lines lead the log.
    """
    names = [f"sdlc {c}" for c in commands] + list(refusals)
    if not names:
        return
    step("what failed")
    for command in commands:
        kept = git_dir(root) / "sdlc" / f"last-{command}.failed"
        if kept.is_file():
            print(kept.read_text(encoding="utf-8", errors="replace").strip("\n"), flush=True)
        else:
            print(f"sdlc {command} failed before it could say which check", flush=True)
    print(f"check: FAILED: {', '.join(names)}", flush=True)


def release_refused(
    tools: Tools, env: Mapping[str, str], event: Mapping[str, Any], root: Path
) -> bool:
    """Whether a `version` dispatch is one `write` would refuse, said before any gate runs.

    `write` opens the release pull request only after `check`, `image` and `boot`
    have passed: half an hour to learn that it cannot (#299). The same refusal
    here takes seconds. A hand-made `chore/release-X.Y.Z` is `write`'s to copy.
    Without one, `write` makes the release commit on the default branch's head,
    which is this checkout, so the same `_bump.release_edits` runs on it here and
    its refusal is the dispatch's. A rollback (with a digest) and the bootstrap
    open no release pull request, so neither is asked. Either way, a CHANGELOG
    entry added to a released section since the newest tag is refused first, and
    so is an `item` that is not a work-item id (aN), or `includes` that are not all ids.
    """
    inputs = event.get("inputs") or {}
    version = str(inputs.get("version") or "").strip()
    if not version or str(inputs.get("digest") or "").strip() or inputs.get("bootstrap"):
        return False
    repo = env.get("GITHUB_REPOSITORY", "")
    item = str(inputs.get("item") or "").strip()
    includes = str(inputs.get("includes") or "")
    for ok, why in (
        (SEMVER.fullmatch(version), f"not X.Y.Z: {version}"),
        (not item or ITEM.fullmatch(item), f"item is not aN: {item!r}"),
        (parse_includes(includes) is not None, f"includes are not all aN: {includes!r}"),
    ):
        if not ok:
            print(f"::error::{why}", flush=True)
            return True
    if since_release_refrozen(tools, env, root):
        return True
    source = f"chore/release-{version}"
    resp = call(tools, env, "GET", f"/repos/{repo}/git/ref/heads/{source}")
    if resp.status == OK:
        return left_behind(tools, env, repo, source)
    if resp.status != NOT_FOUND:
        cannot(f"GET the branch {source} answered {resp.status}: {resp.body[:300]!r}")
    try:
        _bump.release_edits(
            partial(tree_text, root),
            version,
            datetime.now(UTC).date().isoformat(),
            tree_fragments(root),
        )
    except _bump.ReleaseError as err:
        print(f"::error::{repo} has no branch {source}, and no release commit: {err}")
        return True
    print(f"{repo}: no branch {source}; write will make the release commit", flush=True)
    return False


def is_bare_dispatch(event_name: str, event: Mapping[str, Any], env: Mapping[str, str]) -> bool:
    """Whether this is a dispatch from the default branch that names no `version`."""
    return (
        event_name == "workflow_dispatch"
        and env.get("GITHUB_REF")
        == f"refs/heads/{(event.get('repository') or {}).get('default_branch', '')}"
        and not str((event.get("inputs") or {}).get("version") or "").strip()
    )


def is_release_dispatch(
    event_name: str, event: Mapping[str, Any], env: Mapping[str, str], tag: str | None
) -> bool:
    """Whether this is a dispatch from the default branch that names a `version`."""
    return (
        event_name == "workflow_dispatch"
        and tag is None
        and env.get("GITHUB_REF")
        == f"refs/heads/{(event.get('repository') or {}).get('default_branch', '')}"
        and bool(str((event.get("inputs") or {}).get("version") or "").strip())
    )


def dispatch_refused(
    tools: Tools, env: Mapping[str, str], event: Mapping[str, Any], root: Path, tag: str | None
) -> bool:
    """Whether a dispatch is a release `write` would refuse or a `promote_tag` refused."""
    return release_refused(tools, env, event, root) or tag_refused(tools, env, root, tag)


def tag_plan(env: Mapping[str, str], root: Path, repo: str, tag: str | None) -> dict[str, Any]:
    """A `promote_tag` dispatch's plan: an image of the tag's commit, which `env` names.

    Empty for any other event.
    """
    if tag is None:
        return {}
    sha = env.get("GITHUB_SHA", "")
    return {
        "image": bool(images(root, repo)),
        _tagged.INPUT: {"version": _tagged.version_of(tag), "sha": sha},
    }


def tag_refused(tools: Tools, env: Mapping[str, str], root: Path, tag: str | None) -> bool:
    """Whether a `promote_tag` dispatch is refused (`_tagged.refused`), or has no image."""
    if tag is None:
        return False
    repo = env.get("GITHUB_REPOSITORY", "")
    if not images(root, repo):
        print(f"::error::{_tagged.INPUT} {tag} refused: {repo} publishes no image", flush=True)
        return True
    return _tagged.refused(tools, env, root, tag)


def release_tags(tools: Tools, env: Mapping[str, str], root: Path) -> set[str]:
    """The versions origin has a release tag (vX.Y.Z) for, without the `v`."""
    genv = {**env, **git_env(root, env.get("GITHUB_TOKEN", ""), env)}
    out = must(
        tools, ["git", "ls-remote", "--tags", "origin", "refs/tags/v*"], cwd=str(root), env=genv
    )
    names = (line.partition("\t")[2].removeprefix("refs/tags/v") for line in out.splitlines())
    return {n.removesuffix("^{}") for n in names if SEMVER.fullmatch(n.removesuffix("^{}"))}


def refrozen(
    tools: Tools, env: Mapping[str, str], root: Path, base: str, tags: set[str]
) -> dict[str, list[str]]:
    """The entries this tree's CHANGELOG adds to a section `tags` released, by version.

    `base` is a fetched commit and the diff is against its CHANGELOG. A released
    section is frozen: an entry that lands in one got there by a rebase or a merge
    that moved it out of Unreleased, and it would read as shipped in a version that
    never had it (a2017). Only the diff is read (`_bump.frozen_additions`).
    """
    log = root / CHANGELOG
    if not tags or not log.is_file():
        return {}
    genv = {**env, **git_env(root, env.get("GITHUB_TOKEN", ""), env)}
    held = must(
        tools, ["git", "ls-tree", "--name-only", base, "--", CHANGELOG], cwd=str(root), env=genv
    )
    if not held.strip():
        return {}
    old = must(tools, ["git", "show", f"{base}:{CHANGELOG}"], cwd=str(root), env=genv)
    new = log.read_text(encoding="utf-8", errors="replace")
    return _bump.frozen_additions(old, new, tags)


def frozen_refusal(found: Mapping[str, list[str]], what: str) -> bool:
    """Print one error per frozen section `what` added to; whether there was any."""
    for version, entries in found.items():
        print(
            f"::error file={CHANGELOG}::{what} adds to ## [{version}], which v{version} "
            f"released, and a released section is frozen: {'; '.join(entries)}. "
            "Move it to ## [Unreleased].",
            flush=True,
        )
    return bool(found)


def pr_refrozen(
    tools: Tools, env: Mapping[str, str], root: Path, base: str | None
) -> dict[str, list[str]]:
    """`refrozen` for a pull request: against its base, and against the newest tag.

    The base alone misses a release cut while the pull request was open: its base
    predates the release, so an entry a merge drops under the new section reads as
    added to Unreleased, merges green, and blocks the next release (trentina's
    #1005 and #1010). The newest tag is what that release dispatch compares with,
    so the pull request is asked the same question; where both find a section, the
    tag's entries are the precise ones.
    """
    if not (root / CHANGELOG).is_file():
        return {}
    tags = release_tags(tools, env, root)
    found = refrozen(tools, env, root, base, tags) if base else {}
    return {**found, **newest_refrozen(tools, env, root, tags)[1]}


def newest_refrozen(
    tools: Tools, env: Mapping[str, str], root: Path, tags: set[str]
) -> tuple[str, dict[str, list[str]]]:
    """The newest of `tags`, and `refrozen` against its CHANGELOG; ("", {}) for no tags."""
    if not tags:
        return "", {}
    newest = max(tags, key=lambda v: tuple(int(p) for p in v.split(".")))
    genv = {**env, **git_env(root, env.get("GITHUB_TOKEN", ""), env)}
    must(
        tools,
        ["git", "fetch", "-q", "--no-tags", "--depth=1", "origin", f"refs/tags/v{newest}"],
        cwd=str(root),
        env=genv,
    )
    tip = must(tools, ["git", "rev-parse", "FETCH_HEAD"], cwd=str(root), env=genv).strip()
    if not re.fullmatch(r"[0-9a-f]{40}", tip):
        cannot(f"v{newest} resolved to {tip!r}, not a commit sha")
    return newest, refrozen(tools, env, root, tip, tags)


def since_release_refrozen(tools: Tools, env: Mapping[str, str], root: Path) -> bool:
    """`refrozen` for a release or a default-branch push: against the newest tag's CHANGELOG."""
    if not (root / CHANGELOG).is_file():
        return False
    newest, found = newest_refrozen(tools, env, root, release_tags(tools, env, root))
    return frozen_refusal(found, f"the default branch since v{newest}")


def version_refused(root: Path) -> bool:
    """Whether this tree's version strings disagree (`_bump.disagreements`), one error each.

    A pull request's question, so the mismatch fails where it is made: a
    pyproject.toml at "0" or a stale `__version__` used to merge and wait for
    the release, where `write` refused it with an `::error::` nobody watched.
    So is each version LABEL of the Containerfiles at the root, as R2 reads
    them. A name reaches `::error::`, so one that is not plain is refused, by
    its repr, rather than read.
    """
    packages = sorted(
        str(p.relative_to(root))
        for pattern in _bump.PACKAGE_INITS
        for p in root.glob(pattern)
        if p.is_file()
    )
    named = sorted(p.name for p in root.glob("Containerfile*") if p.is_file())
    containerfiles = [n for n in named if _PLAIN_CONTAINERFILE.fullmatch(n)]
    try:
        found = _bump.disagreements(partial(tree_text, root), packages, containerfiles)
    except _bump.ReleaseError as err:
        found = [str(err)]
    found += [
        f"the Containerfile {n!r} has a name its LABEL cannot be checked under: rename it"
        for n in named
        if not _PLAIN_CONTAINERFILE.fullmatch(n)
    ]
    for why in found:
        print(f"::error::version: {why}", flush=True)
    return bool(found)


def bootstrap_refused(root: Path) -> bool:
    """Whether this tree's .sdlc/bin/sdlc is not the bootstrap this image ships.

    Said before the gates run, so it leads the log, and judged on a push as on a
    pull request: a repo nobody opens a pull request on still hears of it.
    """
    why = _bootstrap.stale(root)
    if why:
        print(f"::error::bootstrap: {why}", flush=True)
    return bool(why)


def left_behind(tools: Tools, env: Mapping[str, str], repo: str, source: str) -> bool:
    """Whether the hand-made `source` still holds fragments, which `write` would refuse.

    Its release copies that branch and never compiles them, so they would
    survive the tag and ship again in the next release.
    """
    ref = urllib.parse.quote(source, safe="")
    resp = call(tools, env, "GET", f"/repos/{repo}/contents/{_bump.FRAGMENTS}?ref={ref}")
    if resp.status == NOT_FOUND:
        return False
    if resp.status != OK:
        cannot(f"GET {_bump.FRAGMENTS} on {source} answered {resp.status}: {resp.body[:300]!r}")
    listed = json.loads(resp.body)
    left = _bump.fragment_paths(
        str(e.get("path"))
        for e in (listed if isinstance(listed, list) else [])
        if isinstance(e, dict) and e.get("type") == "file"
    )
    if left:
        print(
            f"::error::{repo} {source} still holds {', '.join(left)}, which would ship again "
            "in the next release: compile them into its section and delete them",
            flush=True,
        )
    return bool(left)


def tree_fragments(root: Path) -> list[str]:
    """The checkout's regular files in changelog.d, its README too: `_bump` picks the fragments.

    A symlink, the directory's or a file's, is never followed: `fragments_refused`
    refuses it by name, so a link to /proc/self/environ is not read into the log.
    """
    where = root / _bump.FRAGMENTS
    if where.is_symlink() or not where.is_dir():
        return []
    return [
        f"{_bump.FRAGMENTS}/{f.name}"
        for f in sorted(where.iterdir())
        if not f.is_symlink() and f.is_file()
    ]


def linked_fragments(root: Path) -> list[str]:
    """changelog.d, or each entry in it, that is a symlink; [] when none is."""
    where = root / _bump.FRAGMENTS
    if where.is_symlink():
        return [_bump.FRAGMENTS]
    if not where.is_dir():
        return []
    return [f"{_bump.FRAGMENTS}/{f.name}" for f in sorted(where.iterdir()) if f.is_symlink()]


def fragments_refused(root: Path, release: bool = False) -> bool:
    """Whether a changelog fragment here is one the release could not compile; said at once.

    Without this a fragment naming no section passes its pull request and
    refuses the release that meets it, weeks later and in someone else's cut.
    So is anything else in changelog.d but its README, which no release would
    ever compile, and, on a `release` branch, any fragment at all: a release
    that leaves one behind ships it again in the next.
    """
    linked = linked_fragments(root)
    if linked:
        print(f"::error::a changelog fragment is a file, never a symlink: {', '.join(linked)}")
        return True
    where = root / _bump.FRAGMENTS
    entries = [
        f"{_bump.FRAGMENTS}/{f.name}" + ("/" if f.is_dir() else "")
        for f in (sorted(where.iterdir()) if where.is_dir() else [])
    ]
    stray = _bump.strays(entries)
    if stray:
        print(
            f"::error::{', '.join(stray)} is not a changelog fragment, so no release would "
            f"compile it: name it {_bump.FRAGMENTS}/<item-or-slug>.md",
            flush=True,
        )
        return True
    left = _bump.fragment_paths(entries)
    if release and left:
        print(
            f"::error::this release still holds {', '.join(left)}, which would ship again in "
            "the next release: compile them into its section and delete them",
            flush=True,
        )
        return True
    try:
        _bump.fragments(partial(tree_text, root), tree_fragments(root))
    except _bump.ReleaseError as err:
        print(
            f"::error::{err}. A fragment's first line is its section ({', '.join(_bump.KINDS)}); "
            "the lines after it are the entry",
            flush=True,
        )
        return True
    return False


def tree_text(root: Path, path: str) -> str | None:
    """`path`'s text in the checkout, or None when it is not a file there."""
    found = root / path
    if not found.is_file():
        return None
    try:
        return found.read_text(encoding="utf-8")
    except UnicodeDecodeError as err:
        raise _bump.ReleaseError(f"{path} is not UTF-8 text: {err}") from err


def rescan(tools: Tools, env: Mapping[str, str], root: Path, repo: str) -> None:
    """`scan` on a default-branch push, where it is a report and not a gate.

    CodeQL and semgrep already judged this tree, in `sdlc ci` here or on its pull
    request. A scan that could not run, or that left a planned check's SARIF out, is
    an error annotation on the run, never the job's 2: that would hold `image` and
    `promote` for a report about code that has passed. A refused upload is a warning.
    The weekly run is where the scan is the verdict, and its 2 stands.
    """
    if scan(tools, env, root, repo, strict=False) == CANNOT_RUN:
        print(
            "::error::the code-scanning scan did not complete; the Security tab is not "
            "current for this commit, and the gates are unaffected",
            flush=True,
        )


def make_plan(
    tools: Tools,
    env: Mapping[str, str],
    root: Path,
    default_push: bool,
    cron: object,
) -> dict[str, Any]:
    """The plan for this event, in the shape `_core.plan` documents; `run` adds `pages`."""
    repo = env.get("GITHUB_REPOSITORY", "")
    out: dict[str, Any] = {
        "image": False,
        "boot": False,
        "release": None,
        "write": False,
        "weekly": cron == WEEKLY,
        "audit": None,
        "assets": False,
        "pages": False,
    }
    own = images(root, repo)
    has_image = bool(own)
    out["boot"] = any(img.settings.get(key) for img in own for key in BOOT_JOB)
    if default_push:
        out["release"] = release_plan(tools, env, root, repo)
        out["image"] = has_image and out["release"] is not None
    elif out["weekly"]:
        out |= rebuild_plan(tools, env, root, repo, poll=False) if has_image else {}
        step("weekly: keepalive")
        api(tools, env, "PUT", f"/repos/{repo}/actions/workflows/ci.yml/enable")
    elif cron == POLL and has_image:
        out |= rebuild_plan(tools, env, root, repo, poll=True)
    # Every scheduled run audits, not the weekly one alone: GitHub drops scheduled
    # runs under load, and a dropped Monday left master unaudited for a week or more
    # while each Dependabot PR's own audit went red on what master carried (a2481).
    if cron in (WEEKLY, POLL):
        step("scheduled: dependency audit")
        out["audit"] = audit(tools, env, root)
    out["assets"] = bool(out["release"]) and "assets" in tool_sdlc(root)
    # A clean report goes to `write` too: it is what closes the alert issue.
    out["write"] = bool(out["release"]) or out["audit"] is not None
    return out


def pages_plan(
    tools: Tools, env: Mapping[str, str], root: Path, *, now: bool, cron: object
) -> bool:
    """Does `pages` run? Only where the tree declares a site: on a default-branch push
    or a bare dispatch, and on the 6-hourly and weekly polls when the products'
    releases differ from what the site serves."""
    if "pages" not in tool_sdlc(root):
        return False
    if now:
        return True
    if cron not in (WEEKLY, POLL):
        return False
    step("poll: the package site against its products' releases")
    return pages.changed(tools, env, root)


def released_here(tools: Tools, env: Mapping[str, str], root: Path) -> bool:
    """Does a release tag (vX.Y.Z) name this very commit? A rebuild publishes only a release."""
    if release_tags_here(tools, env, root):
        return True
    print("rebuild: no release tags this commit")
    return False


def rebuild_plan(
    tools: Tools, env: Mapping[str, str], root: Path, repo: str, *, poll: bool
) -> dict[str, Any]:
    """A scheduled rebuild's `image` and `boot`, and its `rebuild` when it is not the head.

    The head when a release tag names it; else the newest release tag's commit
    (`_tagged.scheduled`), when the App or a maintainer made that tag, whose own
    tree, fetched beside this one, says whether it has an image, a boot job and, for
    the poll, a parent that moved. Unreleased content is never planned (S4).
    """
    if released_here(tools, env, root):
        return {"image": not poll or parent_moved(tools, root, repo)}
    pin = _tagged.scheduled(tools, env)
    if pin is None:
        return {"image": False}
    # Unlike the head, the tag's commit may be on no reviewed branch: the tag itself must
    # be one the App or a maintainer made before its tree is built.
    if (why := _tagged.untrusted(tools, env, repo, f"v{pin['version']}")) is not None:
        cannot(f"{_tagged.REBUILD} v{pin['version']} refused: {why}")
    tree = Path(tempfile.mkdtemp(prefix="sdlc-rebuild-"))
    try:
        fetch_tree(tools, {**env, "GITHUB_SHA": pin["sha"]}, tree, repo)
        own = images(tree, repo)
        image = bool(own) and (not poll or parent_moved(tools, tree, repo))
        boot = any(img.settings.get(key) for img in own for key in BOOT_JOB)
    finally:
        shutil.rmtree(tree, ignore_errors=True)
    return {"image": image, "boot": boot, _tagged.REBUILD: pin} if image else {"image": False}


def pr_files(tools: Tools, env: Mapping[str, str], repo: str, event: dict) -> list[str] | None:
    """Every path this pull request changes, a rename's old path too.

    None when unreadable, or when it changes more files than GitHub lists: then
    every image input counts as changed.
    """
    number = (event.get("pull_request") or {}).get("number")
    if not isinstance(number, int):
        return None
    names: list[str] = []
    for page in range(1, PR_FILES_PAGES + 1):
        path = f"/repos/{repo}/pulls/{number}/files?per_page={PER_PAGE}&page={page}"
        resp = call(tools, env, "GET", path)
        files = resp.json() if resp.status == OK else None
        if not isinstance(files, list):
            return None
        names += [str(f.get("filename", "")) for f in files] + [
            str(f.get("previous_filename", "")) for f in files if f.get("previous_filename")
        ]
        if len(files) < PER_PAGE:
            return names
    return None


def touches(names: Sequence[str], patterns: Sequence[re.Pattern[str]]) -> bool:
    """Does any of `names` match one of `patterns`?"""
    return any(p.match(n) for n in names for p in patterns)


def touches_image(names: Sequence[str] | None, extra: Sequence[re.Pattern[str]] = ()) -> bool:
    """Does this pull request change a Containerfile or a lockfile (IMAGE_INPUTS), or a
    path the repo's [tool.sdlc.image] pr-build-paths or an extra image's inputs name
    (`extra`)? Unreadable (`names` None) is "yes": the gates run.
    """
    if names is None:
        return True
    if any(IMAGE_INPUTS.search(n) for n in names) or touches(names, extra):
        print("gates: this pull request changes the image's inputs: test-building it")
        return True
    print("gates: no image input changed: the image builds at release")
    return False


def fit(plan: dict[str, Any]) -> str:
    """The plan as JSON, small enough for a job output.

    A big audit report is cut to its vulnerable dependencies, the only ones
    `audit_alert` reads (name, version, vulns); a plan still too big, with or
    without an audit, is a 2.
    """
    text = json.dumps(plan)
    audit_report = plan["audit"]
    if len(text.encode()) <= PLAN_LIMIT:
        return text
    if audit_report is None:
        cannot(f"the plan is {len(text.encode())} bytes, over GitHub's job-output limit")
    deps = audit_report["dependencies"]
    plan["audit"] = {**audit_report, "dependencies": [d for d in deps if d.get("vulns")]}
    text = json.dumps(plan)
    if len(text.encode()) > PLAN_LIMIT:
        cannot(f"the plan is {len(text.encode())} bytes even with only the vulnerable dependencies")
    return text


def containerfile(root: Path) -> str | None:
    """The root Containerfile or Dockerfile, Containerfile first."""
    return next((f for f in ("Containerfile", "Dockerfile") if (root / f).is_file()), None)


def launch(
    tools: Tools,
    env: Mapping[str, str],
    root: Path,
    command: str,
    *args: str,
    stream: bool = False,
) -> subprocess.CompletedProcess[str]:
    """The launcher's `command` for this tree, judged by this very image.

    `sdlc launcher <ref>` prints the launcher pinned to the image this job runs,
    as bin/sdlc-bootstrap does on a laptop. It drives the runner's engine through
    the socket, so it mounts the workspace by its host path.
    """
    host, image = host_mount(tools, env, root)
    if "@sha256:" not in image:
        cannot(f"this container's image is not pinned by digest ({image}): no launcher for it")
    script = Path(tempfile.mkdtemp(prefix="sdlc-launcher-")) / "sdlc"
    script.write_text(must(tools, [SDLC, "launcher", image]))
    script.chmod(0o700)
    # The launcher runs git in the mounted workspace (rev-parse, diff): #157.
    child = {
        **env,
        **safe_directory(env, root),
        "SDLC_HOST_REPO": host,
        "CONTAINER_HOST": env.get("CONTAINER_HOST") or SOCKET,
    }
    # The launcher's cache is mounted into nested containers, so it lives on a
    # path the runner's engine can see: the runner's temp, by its host path.
    if env.get("RUNNER_TEMP"):
        cache = Path(env["RUNNER_TEMP"]) / "sdlc-cache"
        cache.mkdir(parents=True, exist_ok=True)
        child["XDG_CACHE_HOME"] = str(cache)
        child["SDLC_HOST_CACHE"] = host_mount(tools, env, cache)[0]
    argv = [str(script), command, *(["--", *args] if args else [])]
    return tools.run(argv, cwd=str(root), env=child, stream=stream)


def diff_base(
    tools: Tools, env: Mapping[str, str], root: Path, event_name: str, event: dict
) -> str | None:
    """The commit `secret-scan` diffs against, fetched into the workspace; None for none.

    The tree is at depth 1, so there is no base to find: the pull request's base, or
    what a push moved from. A new branch has no `before`, so it diffs from the default
    branch's tip. The sha comes from the payload, so it is checked before git sees it.
    """
    pick = BASE_OF.get(event_name)
    if pick is None:
        return None
    sha = pick(event) or ""
    ref = sha
    if not sha or set(sha) == {"0"}:
        branch = (event.get("repository") or {}).get("default_branch") or ""
        if not branch:
            cannot("a push with no `before` and no default branch has no base to diff")
        ref = branch
    elif not re.fullmatch(r"[0-9a-f]{40}", sha):
        cannot(f"the event's base {sha!r} is not a commit sha")
    genv = {**env, **git_env(root, env.get("GITHUB_TOKEN", ""), env)}
    must(
        tools,
        ["git", "fetch", "-q", "--no-tags", "--depth=1", "origin", ref],
        cwd=str(root),
        env=genv,
    )
    if ref == sha:
        return sha
    tip = must(tools, ["git", "rev-parse", "FETCH_HEAD"], cwd=str(root), env=genv).strip()
    if not re.fullmatch(r"[0-9a-f]{40}", tip):
        cannot(f"the default branch's tip {tip!r} is not a commit sha")
    return tip


def gates(
    tools: Tools,
    env: Mapping[str, str],
    root: Path,
    skip: tuple[str, ...] = (),
    base: str | None = None,
) -> int:
    """`sdlc ci` for this tree, through the launcher so repo code runs only nested.

    `skip` is the container gates when `image` runs them on this pull request instead.
    `base` is what `secret-scan` diffs against, as SDLC_DIFF_BASE.
    """
    step("gates: sdlc ci")
    if base:
        env = {**env, "SDLC_DIFF_BASE": base}
    if skip:
        print(f"the container gates run in `image`, on the release build: {', '.join(skip)}")
        given = [s for s in env.get("SDLC_SKIP", "").split(",") if s.strip()]
        env = {**env, "SDLC_SKIP": ",".join([*given, *skip])}
    proc = launch(tools, env, root, "ci", stream=True)
    return proc.returncode if proc.returncode in (CLEAN, FOUND) else CANNOT_RUN


def review(tools: Tools, env: Mapping[str, str], root: Path) -> int:
    """Gourmand for this tree, through the launcher as the gates are; its verdict.

    Run unless the repo skips it in [tool.sdlc.push], the one tier that names it, so
    a repo that opted out of it locally is not judged by it here either.
    """
    step(f"review: sdlc {REVIEW}")
    skip = (tool_sdlc(root).get("push") or {}).get("skip") or []
    if isinstance(skip, list) and REVIEW in skip:
        print(f"review: {REVIEW} is skipped in [tool.sdlc.push]; not run", flush=True)
        return CLEAN
    proc = launch(tools, env, root, REVIEW, stream=True)
    return proc.returncode if proc.returncode in (CLEAN, FOUND) else CANNOT_RUN


def gated_on_pr(tools: Tools, env: Mapping[str, str], repo: str, sha: str | None = None) -> bool:
    """Did the pull request that merged `sha` pass `check` on this very tree?

    `sha` is this run's commit unless named: a push's, or a release dispatch's
    default-branch head. The newest ci.yml run on its merged pull request's head
    must have passed `check` (`_prs.newest_job`), and that job's log must name,
    once, this commit's tree as the tree it checked out, for that pull request
    and its base (`record_tested`). The head's own tree is not the question: a
    pull request's run tests the merge with its base as the base then stood, so
    a retargeted pull request, or one tested over a commit later reverted, merges
    a tree its gates never saw. Anything less and the run gates itself. Main's
    code scanning is then the pull request's: no SARIF is uploaded from here.
    """
    sha = sha or env.get("GITHUB_SHA", "")
    pull = merged_pull(tools, env, repo, sha)
    if pull is None:
        return False
    head = str(pull["head"]["sha"])
    job = newest_job(tools, env, repo, head, REQUIRED_CHECK)
    if job is None or job.get("conclusion") != "success":
        print(f"gates: the newest check of the pull request at {head} did not pass: gating")
        return False
    base = str((pull.get("base") or {}).get("ref") or "")
    want = tested_line(tree_of(tools, env, repo, sha), pull.get("number"), base)
    if tested_by(tools, env, repo, job) != want:
        print("gates: the pull request's check did not record testing this tree: gating")
        return False
    print(f"gates: passed on pull request #{pull.get('number')}, which tested this tree; not rerun")
    return True


def record_tested(tools: Tools, env: Mapping[str, str], root: Path, event: Mapping) -> None:
    """Print the tree this pull request's run checked out, for `gated_on_pr` to read back.

    It is the merge of the head with the base as it stood, not the head's tree.
    """
    pull = event.get("pull_request") or {}
    genv = {**env, **git_env(root, env.get("GITHUB_TOKEN", ""), env)}
    tree = must(tools, ["git", "rev-parse", "HEAD^{tree}"], cwd=str(root), env=genv).strip()
    if not TREE.fullmatch(tree):
        cannot(f"the checkout's tree {tree!r} is not a tree id")
    base = str((pull.get("base") or {}).get("ref") or "")
    print(tested_line(tree, pull.get("number"), base), flush=True)


def pr_gates(
    tools: Tools, env: Mapping[str, str], root: Path, event_name: str, event: dict
) -> tuple[bool, tuple[str, ...], tuple[str, ...]]:
    """Whether this run is a release pull request the gates spare, the gates it skips,
    and the extra images it leaves to release.

    A pull request runs the container gates only when it changes an image input, and
    test-builds an extra image only when it changes that image's own (`image_inputs`):
    trentina-opencv took eight minutes on every pull request that touched any image.
    """
    if event_name != "pull_request":
        return False, (), ()
    record_tested(tools, env, root, event)
    repo = env.get("GITHUB_REPOSITORY", "")
    if release_reused(tools, env, repo, event):
        return True, (), ()
    own = {img.name: image_inputs(root, img) for img in images(root, repo) if not img.root}
    extra = [*pr_build_paths(image_settings(root, repo)), *(p for ps in own.values() for p in ps)]
    names = pr_files(tools, env, repo, event)
    if not touches_image(names, extra):
        return False, CONTAINER_GATES, ()
    if names is None:
        return False, (), ()
    unchanged = tuple(name for name, ps in own.items() if not touches(names, ps))
    for name in unchanged:
        print(f"gates: {name}'s inputs did not change: it builds at release")
    return False, (), unchanged


# A COPY or ADD source that is no path in the build context.
NOT_CONTEXT = re.compile(r"<<|[a-z][a-z0-9+.-]*://|git@", re.IGNORECASE)
GLOB = re.compile(r"[*?\[$]")


def image_inputs(root: Path, img: Image) -> list[re.Pattern[str]]:
    """What one [[tool.sdlc.images]] entry is built from, as path patterns.

    Its Containerfile and the ignore files beside it, and its context directory,
    unless that is `.`, the whole repo, which would build it on every pull request:
    then what it takes from there, each COPY or ADD source but a `--from`, and each
    RUN `--mount` source that names no `from=`. A source with a glob or a variable
    in it counts from where those start. Build-args live in the config, so an entry
    with any counts the config as well.
    """
    cf = Path(img.containerfile or "").as_posix()
    ctx = Path(img.context or ".").as_posix()
    out = [exact(cf), exact(f"{cf}.containerignore"), exact(f"{cf}.dockerignore")]
    if img.settings.get("build-args"):
        out += [exact("pyproject.toml"), exact("sdlc.toml")]
    if ctx != ".":
        return [*out, re.compile(re.escape(ctx) + "/")]
    out += [exact(".containerignore"), exact(".dockerignore")]
    text = (root / cf).read_text(encoding="utf-8", errors="replace")
    return out + [source_pattern(source) for source in context_sources(text)]


def exact(path: str) -> re.Pattern[str]:
    return re.compile(re.escape(path) + "$")


def context_sources(text: str) -> list[str]:
    """The build-context paths a Containerfile's COPY, ADD and RUN --mount read."""
    found: list[str] = []
    for line in logical_lines(text):
        words = line.split()
        op = words[0].upper() if words else ""
        flags = [w for w in words[1:] if w.startswith("--")]
        if op in ("COPY", "ADD") and not any(f.startswith("--from") for f in flags):
            args = words[1 + len(flags) :]
            if args[:1] and args[0].startswith("["):
                try:
                    args = [str(a) for a in json.loads(" ".join(args))]
                except ValueError:
                    args = []
            found += [a for a in args[:-1] if not NOT_CONTEXT.match(a)]
        elif op == "RUN":
            for flag in flags:
                if not flag.startswith("--mount="):
                    continue
                keys = dict(kv.partition("=")[::2] for kv in flag[8:].split(","))
                if "from" not in keys and keys.get("type", "bind") == "bind":
                    found.append(keys.get("source") or keys.get("src") or ".")
    return found


def source_pattern(source: str) -> re.Pattern[str]:
    """A COPY source as a path pattern: the file, or everything under the directory."""
    glob = GLOB.search(source)
    path = source[: glob.start()] if glob else source
    path = path.lstrip("/").removeprefix("./")
    if glob:
        return re.compile(re.escape(path))
    norm = Path(path).as_posix() if path else "."
    return re.compile("" if norm == "." else re.escape(norm) + "(/|$)")


def release_reused(
    tools: Tools, env: Mapping[str, str], repo: str, event: Mapping[str, Any]
) -> bool:
    """Is this pull request the App's release of a commit whose tree `check` passed?

    Its head branch is `ashigaru/release-X.Y.Z` in this repo, its head's tree is
    exactly the release of X.Y.Z on its parent (`_prs.release_of`), that parent is
    the base this run merged into, so the checkout is that same tree, and the
    parent's merged pull request passed `check` on the parent's tree. Then the
    gates already judged every byte but the release's own edits.
    """
    pull = event.get("pull_request") or {}
    head = pull.get("head") or {}
    ref, sha = str(head.get("ref") or ""), str(head.get("sha") or "")
    version = ref.removeprefix(RELEASE_REF)
    if not (
        ref.startswith(RELEASE_REF)
        and SEMVER.fullmatch(version)
        and (head.get("repo") or {}).get("full_name") == repo
        and TREE.fullmatch(sha)
    ):
        return False
    parent = release_of(tools, env, repo, sha, version)
    if parent is None:
        return False
    if parent != str((pull.get("base") or {}).get("sha") or ""):
        print(f"gates: the base moved past {parent}, the release's parent: gating")
        return False
    if not gated_on_pr(tools, env, repo, parent):
        return False
    print(f"gates: the release of {version} on {parent}; only version and changelog are checked")
    return True


def release_plan(tools: Tools, env: Mapping[str, str], root: Path, repo: str) -> dict | None:
    """The release this push merges, as a plan: `write` verifies it again from the API."""
    prs = pulls_of(tools, env, repo, env.get("GITHUB_SHA", ""))
    if not isinstance(prs, list) or len(prs) != 1 or not prs[0].get("merged_at"):
        return None
    pr = prs[0]
    head = pr.get("head") or {}
    version = str(head.get("ref", "")).removeprefix(RELEASE_REF)
    ok = (
        str(head.get("ref", "")).startswith(RELEASE_REF)
        and SEMVER.fullmatch(version)
        and (head.get("repo") or {}).get("full_name") == repo
        and str((pr.get("user") or {}).get("login", "")).endswith("[bot]")
    )
    if not ok:
        return None
    publish = "pypi" if tool_sdlc(root).get("publish") == "pypi" else ""
    return {"version": version, "publish": publish}


def audit(tools: Tools, env: Mapping[str, str], root: Path) -> dict | None:
    """The scheduled dependency audit: pip-audit's JSON report, from the image's own gate.

    `write` hands it to sdlc's `_audit_alert`, which opens, rewrites or
    closes the one alert issue, so a clean report is handed on as well. None when
    there is no Python project to audit, or the repo drops the python stack: a
    bootc repo's pyproject.toml holds [tool.sdlc] and no lockfile to audit (a2492).
    """
    if not (root / "pyproject.toml").is_file():
        return None
    if "python" in (tool_sdlc(root).get("skip-stacks") or []):
        return None
    proc = launch(tools, env, root, "pip-audit", "--report")
    if proc.returncode not in (CLEAN, FOUND):
        cannot(f"pip-audit could not run (exit {proc.returncode})")
    lines = [line for line in proc.stdout.splitlines() if line.startswith(AUDIT_REPORT)]
    if not lines:
        cannot("pip-audit printed no report")
    try:
        report = json.loads(lines[-1].removeprefix(AUDIT_REPORT))
    except ValueError as exc:
        cannot(f"pip-audit's report is not JSON: {exc}")
    if not isinstance(report, dict) or not isinstance(report.get("dependencies"), list):
        cannot("pip-audit's report has no dependencies list")
    return report


def parent_moved(tools: Tools, root: Path, repo: str) -> bool:
    """Has any image's final FROM moved since its published image was built on it?

    One moved rebuilds them all: the image job builds every image, siblings in order,
    so a moved base cascades into what is built FROM it. Unreadable on either side is
    a 2: a poll that guessed "unchanged" would never rebuild.
    """
    return any(moved(tools, root, img) for img in images(root, repo))


def moved(tools: Tools, root: Path, img: Image) -> bool:
    name = img.containerfile or containerfile(root)
    if name is None:
        return False
    text = (root / name).read_text(encoding="utf-8", errors="replace")
    base = final_base(text, build_arg_map(img.settings))
    if base is None:
        return False
    step(f"poll: {img.name} on {base}")
    now = must(tools, ["skopeo", "inspect", "--format", "{{.Digest}}", f"docker://{base}"]).strip()
    published = f"{img.ref}:latest"
    raw = must(tools, ["skopeo", "inspect", f"docker://{published}"])
    try:
        built_on = json.loads(raw).get("Labels", {}).get(BASE_LABEL)
    except (ValueError, AttributeError) as exc:
        cannot(f"{published} did not inspect as JSON: {exc}")
    if not built_on:
        cannot(f"{published} has no {BASE_LABEL} label; cannot tell whether the parent moved")
    return str(built_on) != now


def scan(tools: Tools, env: Mapping[str, str], root: Path, repo: str, *, strict: bool) -> int:
    """`sdlc sarif` for this tree, then its SARIF to code scanning; the scan's verdict.

    Only `sdlc sarif` gets a writable directory the upload reads. It runs CodeQL and
    semgrep, which read the tree and execute none of it; `sdlc ci` runs the repo's
    own code (pytest, conftest, a Containerfile) and is never given one, so nothing
    the repo runs can write what is uploaded. The directory is emptied first, so a
    file left by an earlier run on a reused runner is not sent as this commit's.
    The token stays in this job: the launcher passes nested containers no token.

    `strict` is the weekly run, where the scan IS the verdict: a planned check with
    no SARIF, or SARIF that did not reach code scanning, is a 2. Off it, only the
    missing SARIF is (an error annotation, from `rescan`); a refusal only warns.
    """
    step("scan: sdlc sarif")
    out = Path(env.get("RUNNER_TEMP") or tempfile.gettempdir()) / SARIF_DIR
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    host = host_mount(tools, env, out)[0]
    proc = launch(tools, {**env, "SDLC_HOST_SARIF": host}, root, "sarif", stream=True)
    rc = proc.returncode if proc.returncode in (CLEAN, FOUND) else CANNOT_RUN
    if rc != CLEAN:
        print(f"scan: sdlc sarif exited {proc.returncode}", flush=True)
    # A scan that could not run says why itself; one that did must account for
    # every check it planned.
    missing = expected_missing(out) if rc != CANNOT_RUN else False
    refused = upload_sarif(tools, env, repo, out, strict=strict)
    return CANNOT_RUN if missing or (strict and refused) else rc


def expected_missing(out: Path) -> bool:
    """Did a check the planner listed leave no SARIF? Each one is an error annotation."""
    try:
        planned = (out / SARIF_PLANNED).read_text(encoding="utf-8").split()
    except OSError:
        print("::error::sdlc sarif wrote no list of what it planned", flush=True)
        return True
    missing = [c for c in planned if c in SARIF_FILES and not (out / SARIF_FILES[c][1]).is_file()]
    for c in missing:
        print(f"::error::{c} ran under sdlc sarif and wrote no {SARIF_FILES[c][1]}", flush=True)
    return bool(missing)


def upload_sarif(
    tools: Tools, env: Mapping[str, str], repo: str, root: Path, *, strict: bool
) -> bool:
    """Send each SARIF the scan left to the Security tab, under its own category.

    True when any did not get there: unreadable, too big, or refused. `strict`
    makes each an error annotation, a warning otherwise. A repo where code scanning
    is not offered at all (a private one on GitHub Free answers 403 and says so)
    is not a failure in either: nothing it could fix would get the upload in.
    """
    level = "error" if strict else "warning"
    failed = False
    for category, fname in SARIF_FILES.values():
        path = root / fname
        if not path.is_file():
            print(f"no {fname}: nothing to upload for {category}", flush=True)
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"::{level}::{fname} is not readable SARIF, not uploaded: {exc}", flush=True)
            failed = True
            continue
        runs = doc.get("runs") if isinstance(doc, dict) else None
        if not isinstance(runs, list) or not all(isinstance(r, dict) for r in runs):
            print(f"::{level}::{fname} has no SARIF runs, not uploaded", flush=True)
            failed = True
            continue
        for r in runs:
            r.setdefault("automationDetails", {})["id"] = f"{category}/"
        packed = gzip.compress(json.dumps(doc).encode())
        if len(packed) > SARIF_LIMIT:
            print(
                f"::{level}::{fname} is {len(packed)} bytes gzipped, over GitHub's limit",
                flush=True,
            )
            failed = True
            continue
        body = {
            "commit_sha": env.get("GITHUB_SHA", ""),
            "ref": env.get("GITHUB_REF", ""),
            "sarif": base64.b64encode(packed).decode(),
        }
        resp = call(tools, env, "POST", f"/repos/{repo}/code-scanning/sarifs", body)
        if resp.status in (200, 201, ACCEPTED):
            print(f"uploaded {fname} as {category}", flush=True)
            continue
        said = resp.body.decode(errors="replace")
        if resp.status == FORBIDDEN and NO_CODE_SCANNING.search(said):
            print(f"::warning::code scanning is not offered here; {fname} not uploaded", flush=True)
            continue
        print(
            f"::{level}::uploading {fname} answered {resp.status}: {resp.body[:300]!r}", flush=True
        )
        failed = True
    return failed
