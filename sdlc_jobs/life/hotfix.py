"""`sdlc hotfix`: a small fix, merged, released and deployed (docs/lifecycle.md).

It is `release` and `deploy` with a guard and a pull request in front, nothing
new. bin/sdlc owns what needs the host -- the branch, the commit and the push,
each through the repo's own hooks -- and asks this module, in the image, what
to do:

    guard      read-only, before anything is written: the change in the
               working tree is small, touches nothing a hotfix may not, and
               sits on the default branch at origin's head. Prints the plan,
               `key TAB value`: branch, subject, and trailer (with --item)
    changelog  read-write: the subject's line under `## [Unreleased]`
    deploys    `yes` when the repo declares [tool.sdlc.deploy], else `no`

Then three steps, each in a container of its own with only the github
credential (_runner), each reading back what it needs from the forge:

    pr       opens the pull request for the pushed branch, title ending
             ` (aN)` and body ending `Ashigaru-Item: aN`. `--until pr` stops
             here: it is how a seat, which never merges, hands a change over
    checks   waits for the required checks on the PR's head; a Gatehouse
             finding with no answer is a 1 that lists it. hotfix never
             answers a finding itself
    merged   squash, pinned to the head whose checks passed, onto a default
             branch that head already holds, so the merge's tree is the tree
             that was judged

bin/sdlc then runs `sdlc release` and, when the repo declares one,
`sdlc deploy`: hotfix reimplements neither.

Nothing pre-existing is adopted. Without --resume, `pr` refuses a branch that
already has a pull request, and the later steps take only the one PR on this
clone's branch whose head is this clone's HEAD. `--resume owner/repo#N` names
the hotfix PR to carry on with, and only a PR that a hotfix would have opened
-- this repo, a fix/ branch into the default branch, the item's title and
trailer -- is carried on.
"""

from __future__ import annotations

import argparse
import base64
import fnmatch
import os
import re
import stat
import subprocess
import sys
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from sdlc_jobs import _bump, gate
from sdlc_jobs._core import CLEAN, FOUND, ITEM, CannotRunError, tool_sdlc
from sdlc_jobs._github import Api, ApiError
from sdlc_jobs.life import _runner, release
from sdlc_jobs.life._runner import RefusedError, Run, Step, Wait, wait_for

COMMAND = "hotfix"
REPO_ROOT = Path("/repo")
BRANCH = "fix/"
CHANGELOG = "CHANGELOG.md"
TRAILER = "Ashigaru-Item"
NORMAL_PATH = "use the normal path: a branch, `sdlc push` and a pull request"
MAX_FILES = 3
DEFAULT_MAX_LINES = 20
CEILING = 50
SLUG_MAX = 40
SUBJECT_MAX = 100
# The most an untracked file may hold to be read at all: far past what 50 lines
# of source need, and small enough that the guard never holds a large file.
UNTRACKED_MAX_BYTES = 64 * 1024
# The line every hotfix PR's body carries, so --resume can tell one from any fix/ PR.
MARKER = "opened by `sdlc hotfix`"
# A hotfix subject: fix or perf, an optional scope, never a `!`.
SUBJECT = re.compile(r"(?P<type>fix|perf)(?:\((?P<scope>[A-Za-z0-9._/-]+)\))?: (?P<text>\S.*)")
# The Keep a Changelog section each type's entry goes under.
SECTION = {"fix": "### Fixed", "perf": "### Changed"}
# What a hotfix never touches: dependencies, the container build, the
# workflows, the hooks and sdlc's own config (which also holds this guard's),
# migrations. Each matches the path or any tail of it; a repo's
# [tool.sdlc.hotfix] deny globs add to this and never take away.
DENIED = (
    "*.lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "go.sum",
    "go.mod",
    "package.json",
    "Cargo.toml",
    "requirements*.txt",
    "pyproject.toml",
    "sdlc.toml",
    "Containerfile*",
    "Dockerfile*",
    ".github/*",
    ".sdlc/*",
    ".pre-commit*",
    "*migrations/*",
    "alembic/*",
)
CONFIG_KEYS = ("max-lines", "deny")
_NOT_FOUND = 404
_REFUSED = (405, 409)

# How long each wait gives the forge, and how often it asks.
WAITS = {"checks": (3600.0, 30.0)}
ENV: Mapping[str, str] = os.environ
TIMER: tuple[Callable[[], float], Callable[[float], None]] = release.TIMER


def git(*args: str) -> str | None:
    """git's stdout in the clone bin/sdlc mounted, or None when git says no."""
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), *args], capture_output=True, text=True, check=False
    )
    return proc.stdout if proc.returncode == 0 else None


# GitHub as the github credential sees it; the suite replaces it.
connect = release.connect


# --- what every half works out the same way -------------------------------------


@dataclass(frozen=True)
class Asked:
    """The person's arguments, checked."""

    message: str | None
    item: str | None
    resume: str | None
    with_unreleased: bool

    @property
    def kind(self) -> str:
        return subject_of(self.message)["type"]

    @property
    def branch(self) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", subject_of(self.message)["text"].lower()).strip("-")
        slug = slug[:SLUG_MAX].rsplit("-", 1)[0] if len(slug) > SLUG_MAX else slug
        return BRANCH + "-".join(p for p in (self.item, slug or "hotfix") if p)

    @property
    def title(self) -> str:
        return f"{self.message} ({self.item})" if self.item else str(self.message)

    @property
    def trailer(self) -> str | None:
        return f"{TRAILER}: {self.item}" if self.item else None


def subject_of(message: str | None) -> re.Match[str]:
    """The subject's parts, or a 1: a hotfix is a `fix:` or a `perf:`, never a feat."""
    m = SUBJECT.fullmatch(message or "")
    if not m or len(message or "") > SUBJECT_MAX:
        raise RefusedError(
            f"a hotfix's subject is `fix: ...` or `perf: ...` in one line of at most "
            f"{SUBJECT_MAX} characters, not {message!r}: a feat is not a hotfix; {NORMAL_PATH}"
        )
    return m


def asked_of(args: argparse.Namespace) -> Asked:
    """The arguments, checked; an agent without an item is a 1, a malformed one a 2."""
    if args.item is not None and not ITEM.fullmatch(args.item):
        raise CannotRunError(f"--item wants aN, not {args.item!r}")
    if ENV.get("JOSUI_NAME") and args.item is None:
        raise RefusedError(
            "an agent hotfixes under a work item: pass --item aN (JOSUI_NAME is set)"
        )
    if args.resume is not None:
        _runner.parse_ref(args.resume)
    elif args.message is None:
        raise CannotRunError(
            "--message 'fix: ...' says what the hotfix is; only --resume needs none"
        )
    asked = Asked(args.message, args.item, args.resume, args.with_unreleased)
    if asked.message is not None:
        subject_of(asked.message)
    return asked


# --- the guard: before anything is written --------------------------------------


@dataclass(frozen=True)
class Change:
    """One path the change touches, and its lines added and removed."""

    path: str
    lines: int | None  # None: binary, which no line count describes
    gitlink: bool = False  # a submodule's pointer, which a line count hides


GITLINK = "160000"


def gitlinks(raw: str) -> set[str]:
    """The paths `git diff --raw -z` shows as a submodule pointer on either side."""
    words = [w for w in raw.split("\0") if w]
    found = set()
    for meta, path in zip(words[::2], words[1::2], strict=False):
        old, new = meta.lstrip(":").split(" ")[:2]
        if GITLINK in (old, new):
            found.add(path)
    return found


def untracked_lines(path: str) -> int | None:
    """An untracked file's line count, None when binary; a 1 for anything but a small file.

    lstat, never stat: a link to /dev/zero or a pipe would otherwise be read forever.
    """
    try:
        found = os.lstat(REPO_ROOT / path)
        if not stat.S_ISREG(found.st_mode):
            raise RefusedError(
                f"the untracked {path} is not a regular file (a link, a pipe or a device); "
                f"{NORMAL_PATH}"
            )
        if found.st_size > UNTRACKED_MAX_BYTES:
            raise RefusedError(
                f"the untracked {path} is {found.st_size} bytes, more than a hotfix carries; "
                f"{NORMAL_PATH}"
            )
        content = (REPO_ROOT / path).read_bytes()
    except OSError as exc:
        raise CannotRunError(f"cannot read the untracked {path}: {exc}") from exc
    if b"\0" in content:
        return None
    return content.count(b"\n") + (bool(content) and not content.endswith(b"\n"))


def changes(base: str | None = None) -> list[Change]:
    """Every path the working tree changes against HEAD, untracked files included;
    or, given `base`, every path HEAD's commits change since it.

    Renames are a delete and an add, so both paths meet the deny list.
    """
    span = [base, "HEAD"] if base else ["HEAD"]
    out = git("diff", *span, "--numstat", "--no-renames", "-z")
    raw = git("diff", *span, "--raw", "--no-renames", "-z")
    untracked = "" if base else git("ls-files", "--others", "--exclude-standard", "-z")
    if out is None or raw is None or untracked is None:
        raise CannotRunError(f"git could not diff the change against {base or 'HEAD'}")
    links = gitlinks(raw)
    found = []
    for line in filter(None, out.split("\0")):
        added, removed, path = line.split("\t", 2)
        binary = "-" in (added, removed)
        lines = None if binary else int(added) + int(removed)
        found.append(Change(path, lines, path in links))
    for path in filter(None, untracked.split("\0")):
        if len(found) > MAX_FILES:
            break  # already more files than a hotfix may change: read no more
        found.append(Change(path, untracked_lines(path)))
    return found


def denied(path: str, extra: Sequence[str]) -> str | None:
    """The deny glob `path` (or any tail of it) matches, or None."""
    parts = PurePosixPath(path).parts
    tails = ["/".join(parts[i:]) for i in range(len(parts))]
    return next(
        (g for g in (*DENIED, *extra) if any(fnmatch.fnmatchcase(t, g) for t in tails)), None
    )


def limits(root: Path) -> tuple[int, tuple[str, ...]]:
    """[tool.sdlc.hotfix]'s max-lines (default 20, at most 50) and deny globs; a 2 if malformed."""
    table = tool_sdlc(root).get("hotfix", {})
    if not isinstance(table, dict):
        raise CannotRunError("[tool.sdlc.hotfix] is not a table")
    stray = sorted(set(table) - set(CONFIG_KEYS))
    if stray:
        raise CannotRunError(f"[tool.sdlc.hotfix] has keys sdlc does not know: {', '.join(stray)}")
    most = table.get("max-lines", DEFAULT_MAX_LINES)
    if type(most) is not int or not 1 <= most <= CEILING:
        raise CannotRunError(
            f"[tool.sdlc.hotfix] max-lines is a whole number 1..{CEILING}: {most!r}"
        )
    deny = table.get("deny", [])
    if not isinstance(deny, list) or not all(isinstance(g, str) and g for g in deny):
        raise CannotRunError("[tool.sdlc.hotfix] deny is a list of globs")
    return most, tuple(deny)


def default_branch() -> str:
    """origin's default branch, as `git remote set-head origin -a` recorded it."""
    ref = (git("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD") or "").strip()
    if not ref.startswith("origin/"):
        raise CannotRunError("origin/HEAD is not set: git remote set-head origin -a")
    return ref.removeprefix("origin/")


def at_origin() -> None:
    """A 1 unless this clone is on the default branch at origin's head: only the change ships."""
    default = default_branch()
    on = (git("symbolic-ref", "--quiet", "--short", "HEAD") or "").strip()
    if on != default:
        raise RefusedError(
            f"a hotfix starts on {default}, and this clone is on {on or 'no branch'}"
        )
    head = (git("rev-parse", "HEAD") or "").strip()
    there = (git("rev-parse", f"origin/{default}") or "").strip()
    if not head or head != there:
        raise RefusedError(
            f"this clone's {default} is at {head[:12] or 'nothing'} and origin's at {there[:12]}: "
            f"a hotfix carries only the uncommitted change, so pull or push those commits first"
        )


def allowed(found: list[Change], root: Path) -> int:
    """A 1 when a path is one a hotfix never touches; else the most lines it may change."""
    for change in found:
        glob = denied(change.path, ())
        if glob is not None:
            raise RefusedError(f"a hotfix never touches {change.path} ({glob}); {NORMAL_PATH}")
    # Read only once none of sdlc's config is in the change: a change never loosens its own guard.
    most, extra = limits(root)
    for change in found:
        glob = denied(change.path, extra)
        if glob is not None:
            raise RefusedError(
                f"{change.path} is denied to a hotfix by [tool.sdlc.hotfix] ({glob}); {NORMAL_PATH}"
            )
    return most


def carried_on(asked: Asked) -> list[Change] | None:
    """On the hotfix's own branch, the change its commits make since the default branch.

    How a hotfix whose commit or push hook refused carries on: fixed, committed
    and pushed by hand, it starts again at `pr`, judged as it was the first time.
    None anywhere else. CHANGELOG.md is judged by `only_ours`, not counted, as
    the line `changelog` writes never is.
    """
    on = (git("symbolic-ref", "--quiet", "--short", "HEAD") or "").strip()
    if on != asked.branch:
        return None
    if (git("status", "--porcelain") or "").strip():
        raise RefusedError(f"{on} has uncommitted changes: commit them through the hook first")
    base = (git("merge-base", f"origin/{default_branch()}", "HEAD") or "").strip()
    if not base:
        raise CannotRunError(f"{on} shares no history with origin/{default_branch()}")
    return [c for c in changes(base) if c.path != CHANGELOG]


def only_ours(
    entries: list[str] | None, asked: Asked, where: str, pending: Sequence[str] = ()
) -> None:
    """A 1 unless Unreleased holds nothing but this hotfix's entry, or --with-unreleased.

    Anything else there, or a changelog.d fragment in `pending`, is another
    change its release would ship unreviewed.
    """
    if entries is None:
        raise RefusedError(f"{CHANGELOG} at {where} has no `## [Unreleased]`")
    others = [e for e in entries if e != entry(asked)]
    if (others or pending) and not asked.with_unreleased:
        held = " and ".join(
            [f"{len(others)} entries"] * bool(others)
            + [f"{len(pending)} {_bump.FRAGMENTS} fragments"] * bool(pending)
        )
        raise RefusedError(
            f"{CHANGELOG}'s Unreleased at {where} holds {held} besides this "
            f"hotfix's, which its release would ship unreviewed: release them first, "
            f"or say --with-unreleased"
        )


def guard(asked: Asked, root: Path) -> tuple[list[Change], bool]:
    """The change, and whether it is already committed on its branch; a 1 saying why not."""
    found = carried_on(asked)
    resumed = found is not None
    if found is None:
        at_origin()
        found = changes()
    if not found:
        raise RefusedError("the change touches nothing: there is nothing to hotfix")
    most = allowed(found, root)
    linked = [c.path for c in found if c.gitlink]
    if linked:
        raise RefusedError(f"a hotfix never moves a submodule: {', '.join(linked)}; {NORMAL_PATH}")
    if len(found) > MAX_FILES:
        raise RefusedError(
            f"a hotfix changes at most {MAX_FILES} files, and this changes {len(found)}; "
            f"{NORMAL_PATH}"
        )
    binary = [c.path for c in found if c.lines is None]
    if binary:
        raise RefusedError(
            f"a hotfix changes text, and {', '.join(binary)} is binary; {NORMAL_PATH}"
        )
    total = sum(c.lines or 0 for c in found)
    if total > most:
        raise RefusedError(
            f"a hotfix changes at most {most} lines, and this changes {total}; {NORMAL_PATH}"
        )
    pending = (git("ls-tree", "--name-only", "HEAD", f"{_bump.FRAGMENTS}/") or "").splitlines()
    only_ours(
        _bump.unreleased_entries(git("show", f"HEAD:{CHANGELOG}") or ""),
        asked,
        "HEAD",
        _bump.fragment_paths(pending),
    )
    return found, resumed


def entry(asked: Asked) -> str:
    """The CHANGELOG line: the subject's text, and the item."""
    text = subject_of(asked.message)["text"]
    return f"- {text} ({asked.item})" if asked.item else f"- {text}"


def with_entry(text: str, asked: Asked) -> str:
    """`text` with the hotfix's entry first under its section of `## [Unreleased]`."""
    m = _bump._SECTION.search(text)
    if m is None:
        raise RefusedError(f"{CHANGELOG} has no `## [Unreleased]` for the hotfix's entry")
    heading = SECTION[asked.kind]
    body = m["body"]
    under = re.search(rf"^{re.escape(heading)}[ \t]*\n(?:[ \t]*\n)*", body, re.MULTILINE)
    if under is not None:
        body = f"{body[: under.end()]}{entry(asked)}\n{body[under.end() :]}"
    else:
        rest = body.lstrip("\n")
        body = f"\n\n{heading}\n\n{entry(asked)}\n" + (f"\n{rest}" if rest else "\n")
    return f"{text[: m.start('body')]}{body}{text[m.end('body') :]}"


# --- the steps' view of the forge -----------------------------------------------


@dataclass
class Hotfix:
    """What every step knows of the hotfix: GitHub, the repo, its default branch, the asking."""

    api: Api
    repo: str
    default: str
    asked: Asked

    def ref(self, number: object) -> str:
        return f"{self.repo}#{number}"


_KNOWN: dict[int, Hotfix] = {}


def hotfix_of(run: Run) -> Hotfix:
    """What this step knows, from origin, GitHub and the arguments; once per run of a step."""
    if id(run) not in _KNOWN:
        asked = asked_of(parser().parse_args(run.argv))
        api = connect(run)
        repo, default = release.identity(api)
        _KNOWN[id(run)] = Hotfix(api, repo, default, asked)
    return _KNOWN[id(run)]


def local(*args: str) -> str:
    got = (git(*args) or "").strip()
    if not got:
        raise CannotRunError(f"git {' '.join(args)} answered nothing in this clone")
    return got


def branch_pulls(hx: Hotfix, branch: str) -> list[dict[str, Any]]:
    """Every PR, any state, from this repo's `branch`."""
    owner = hx.repo.split("/", 1)[0]
    found = hx.api.request(
        "GET", f"/repos/{hx.repo}/pulls?head={owner}:{branch}&state=all&per_page=100"
    )
    return [
        p
        for p in found or []
        if (p.get("head") or {}).get("ref") == branch
        and ((p.get("head") or {}).get("repo") or {}).get("full_name", "").lower()
        == hx.repo.lower()
    ]


def hotfix_pull(hx: Hotfix, pull: Mapping[str, Any]) -> Asked:
    """What `pull` asks, when it is one a hotfix would have opened here for this item; a 1 if not.

    Its subject comes from its title, so a --resume that names no --message
    still knows the CHANGELOG entry that is the hotfix's own.
    """
    where = hx.ref(pull.get("number"))
    head, base = pull.get("head") or {}, pull.get("base") or {}
    if ((head.get("repo") or {}).get("full_name") or "").lower() != hx.repo.lower():
        raise RefusedError(f"{where} comes from another repo, not {hx.repo}")
    if not str(head.get("ref", "")).startswith(BRANCH):
        raise RefusedError(f"{where} is not on a {BRANCH} branch: {head.get('ref')!r}")
    if base.get("ref") != hx.default:
        raise RefusedError(f"{where} is into {base.get('ref')!r}, not {hx.default}")
    if pull.get("state") != "open" and not pull.get("merged_at"):
        raise RefusedError(f"{where} was closed unmerged; start the hotfix again")
    # Its title, branch and body are exactly what `pr` writes for this subject and item,
    # so a fix/ PR opened any other way is never carried on, with --item or without.
    item = hx.asked.item
    title, body = str(pull.get("title") or ""), str(pull.get("body") or "").rstrip()
    message = title.removesuffix(f" ({item})") if item else title
    if item is not None and message == title:
        raise RefusedError(f"{where} is not filed under {item}: its title says not")
    try:
        canonical = Asked(message, item, None, hx.asked.with_unreleased)
        made = canonical.branch
    except RefusedError as exc:
        raise RefusedError(f"{where}'s title is not a hotfix's: {exc}") from exc
    if head.get("ref") != made:
        raise RefusedError(f"{where} is on {head.get('ref')!r}, not {made}, its title's branch")
    if MARKER not in body:
        raise RefusedError(f"{where} was not opened by sdlc hotfix: its body does not say so")
    if canonical.trailer is not None and not body.endswith(canonical.trailer):
        raise RefusedError(f"{where} is not filed under {item}: its trailer says not")
    return canonical


def changelog_at(hx: Hotfix, ref: str) -> list[str] | None:
    """The Unreleased entries of CHANGELOG.md at `ref` on the forge; None when it has none."""
    path = f"/repos/{hx.repo}/contents/{CHANGELOG}?ref={urllib.parse.quote(ref, safe='')}"
    try:
        found = hx.api.request("GET", path) or {}
    except ApiError as err:
        if err.status != _NOT_FOUND:
            raise
        return None
    if found.get("encoding") != "base64" or not isinstance(found.get("content"), str):
        raise CannotRunError(
            f"GitHub answered {CHANGELOG} at {ref[:12]} in a shape sdlc cannot read"
        )
    return _bump.unreleased_entries(base64.b64decode(found["content"]).decode())


def fragments_at(hx: Hotfix, ref: str) -> list[str]:
    """The changelog.d fragments at `ref` on the forge; [] when there is no changelog.d."""
    path = f"/repos/{hx.repo}/contents/{_bump.FRAGMENTS}?ref={urllib.parse.quote(ref, safe='')}"
    try:
        found = hx.api.request("GET", path) or []
    except ApiError as err:
        if err.status != _NOT_FOUND:
            raise
        return []
    if not isinstance(found, list):
        raise CannotRunError(
            f"GitHub answered {_bump.FRAGMENTS} at {ref[:12]} in a shape sdlc cannot read"
        )
    return _bump.fragment_paths(
        str(e.get("path")) for e in found if isinstance(e, dict) and e.get("type") == "file"
    )


def unshipped(hx: Hotfix, pull: Mapping[str, Any]) -> None:
    """A 1 when the newest vX.Y.Z tag already holds the PR's merge: that release shipped it.

    Adopting it again would release whatever Unreleased holds today under its name.
    """
    newest = release.tags(hx.api, hx.repo)
    commit = str(pull.get("merge_commit_sha") or "")
    if not newest or not commit:
        return
    compared = hx.api.request("GET", f"/repos/{hx.repo}/compare/v{newest[0]}...{commit}") or {}
    if compared.get("status") in ("behind", "identical"):
        raise RefusedError(
            f"{hx.ref(pull.get('number'))} merged before v{newest[0]}, which shipped it: "
            f"deploy that release with sdlc deploy --version {newest[0]}, if it is not running"
        )


def the_pull(run: Run, hx: Hotfix) -> dict[str, Any]:
    """This run's hotfix PR: the one --resume names, else the one on this clone's branch.

    Without --resume, the branch has exactly one PR and its head is this
    clone's HEAD, which `pr` made sure of when it opened it.
    """
    if hx.asked.resume is not None:
        named, number = _runner.parse_ref(hx.asked.resume)
        if named.lower() != hx.repo.lower():
            raise CannotRunError(f"--resume names {named}, and this clone is {hx.repo}")
        pull = hx.api.request("GET", f"/repos/{hx.repo}/pulls/{number}") or {}
    else:
        branch = local("symbolic-ref", "--quiet", "--short", "HEAD")
        found = branch_pulls(hx, branch)
        if len(found) != 1:
            raise CannotRunError(
                f"{branch} has {len(found)} pull requests, and this run opened one: "
                f"name it with --resume owner/repo#N"
            )
        pull = found[0]
        if (pull.get("head") or {}).get("sha") != local("rev-parse", "HEAD"):
            raise RefusedError(
                f"{hx.ref(pull.get('number'))}'s head is not this clone's HEAD: "
                f"something else was pushed; carry it on with --resume once it is read"
            )
    hotfix_pull(hx, pull)
    run.resume_ref = hx.ref(pull["number"])
    return pull


def resuming(run: Run) -> bool:
    """Is this run carrying on with the PR --resume names, which a hotfix would have opened?"""
    hx = hotfix_of(run)
    if hx.asked.resume is None:
        return False
    the_pull(run, hx)
    return True


def landed(run: Run) -> bool:
    """Has this run's PR merged as the tree that passed? A merge of any other tree is a 1."""
    hx = hotfix_of(run)
    pull = the_pull(run, hx)
    if not pull.get("merged_at"):
        return False
    release.as_passed(hx, pull["number"], pull["head"]["sha"])
    unshipped(hx, pull)
    asked = hotfix_pull(hx, pull)
    only_ours(
        changelog_at(hx, hx.default),
        asked,
        f"{hx.default}, where the release cuts",
        fragments_at(hx, hx.default),
    )
    return True


# --- the steps --------------------------------------------------------------------


def step_pr(run: Run) -> None:
    hx = hotfix_of(run)
    branch = local("symbolic-ref", "--quiet", "--short", "HEAD")
    if branch != hx.asked.branch:
        raise RefusedError(
            f"this clone is on {branch}, and this hotfix's branch is {hx.asked.branch}"
        )
    head = local("rev-parse", "HEAD")
    there = branch_pulls(hx, branch)
    if there:
        ref = hx.ref(there[0].get("number"))
        raise RefusedError(
            f"{branch} already has {ref}; a hotfix opens its own, so carry that one on "
            f"with --resume {ref} if it is this hotfix"
        )
    quoted = urllib.parse.quote(branch, safe="")
    try:
        pushed = (hx.api.request("GET", f"/repos/{hx.repo}/branches/{quoted}") or {}).get("commit")
    except ApiError as err:
        if err.status != _NOT_FOUND:
            raise
        pushed = None
    if (pushed or {}).get("sha") != head:
        raise RefusedError(
            f"origin's {branch} is not this clone's HEAD {head[:12]}: "
            "push it through the hook first"
        )
    body = (
        f"{hx.asked.message}\n\nA hotfix, {MARKER} (docs/lifecycle.md): "
        f"at most {MAX_FILES} files and {CEILING} lines, nothing a hotfix may not touch."
    )
    if hx.asked.trailer:
        body += f"\n\n{hx.asked.trailer}"
    pull = hx.api.request(
        "POST",
        f"/repos/{hx.repo}/pulls",
        {"title": hx.asked.title, "head": branch, "base": hx.default, "body": body},
    )
    run.resume_ref = hx.ref((pull or {}).get("number"))
    run.say(f"hotfix PR: {(pull or {}).get('html_url', run.resume_ref)}")


def judged(hx: Hotfix, pull: Mapping[str, Any]) -> bool | None:
    """True once every required check passed; None while any is pending.

    A finished Gatehouse review with a required finding unanswered is a 1
    listing each, without waiting for the gate to fail on it.
    """
    problem, found = gate.findings(hx.api, hx.repo, pull)
    if not problem and found:
        listed = "\n".join(f"{f['finding']}\n  {f['url']}" for f in found)
        raise RefusedError(
            f"Gatehouse left {len(found)} finding(s) with no answer on "
            f"{hx.ref(pull['number'])}; answer each, then --resume it:\n{listed}"
        )
    return release.judged(hx, pull, "the hotfix PR")


def green(hx: Hotfix, pull: Mapping[str, Any]) -> None:
    timeout, every = WAITS["checks"]
    wait = Wait("the hotfix PR's required checks", str(pull.get("html_url", "")), timeout, every)
    wait_for(lambda: judged(hx, pull), wait, TIMER)


def step_checks(run: Run) -> None:
    hx = hotfix_of(run)
    pull = the_pull(run, hx)
    if not pull.get("merged_at"):
        green(hx, pull)
    run.say(f"every required check passed on {pull['head']['sha'][:12]}")


def holds(hx: Hotfix, head: str) -> None:
    """A 1 unless `head` holds the default branch: a squash then merges the tree that was judged."""
    compared = hx.api.request("GET", f"/repos/{hx.repo}/compare/{hx.default}...{head}") or {}
    if compared.get("status") not in ("ahead", "identical"):
        raise RefusedError(
            f"{hx.default} moved after the hotfix branched, so its merge would be a tree nobody "
            f"judged: bring {hx.default} into the branch, push it through the hook, then --resume"
        )


def step_merged(run: Run) -> None:
    hx = hotfix_of(run)
    pull = the_pull(run, hx)
    head = pull["head"]["sha"]
    # This step's own read of the head: the merge is pinned to the head it judged.
    release.flagged(hx, pull)
    green(hx, pull)
    holds(hx, head)
    # The head holds the default branch, so whatever else Unreleased holds there ships too.
    only_ours(
        changelog_at(hx, head),
        hotfix_pull(hx, pull),
        f"the PR's head {head[:12]}",
        fragments_at(hx, head),
    )
    try:
        hx.api.request(
            "PUT",
            f"/repos/{hx.repo}/pulls/{pull['number']}/merge",
            {"merge_method": "squash", "sha": head},
        )
    except ApiError as err:
        if err.status not in _REFUSED:
            raise
        again = hx.api.request("GET", f"/repos/{hx.repo}/pulls/{pull['number']}") or {}
        if not again.get("merged_at"):
            raise RefusedError(
                f"GitHub would not merge {run.resume_ref} at {head[:12]}: {err}"
            ) from err
        run.say(f"{run.resume_ref} was already merged")
    release.as_passed(hx, pull["number"], head)
    merged = hx.api.request("GET", f"/repos/{hx.repo}/pulls/{pull['number']}") or {}
    run.say(f"merged {run.resume_ref} at {head[:12]}")
    run.result = {"pr": run.resume_ref, "commit": merged.get("merge_commit_sha")}


STEPS = [
    Step("pr", step_pr, done=resuming, needs=("github",)),
    Step("checks", step_checks, done=landed, needs=("github",)),
    Step("merged", step_merged, done=landed, needs=("github",)),
]


def parser() -> argparse.ArgumentParser:
    p = _runner.parser(COMMAND, STEPS)
    p.add_argument("--message", help="the subject, `fix: ...` or `perf: ...`")
    p.add_argument("--item", help="the work item this hotfix is filed under, aN")
    p.add_argument(
        "--with-unreleased",
        action="store_true",
        help="ship what Unreleased already holds in the hotfix's release",
    )
    return p


# --- the host half's questions ------------------------------------------------------


def host(word: str, argv: list[str]) -> int:
    """`guard`, `changelog` or `deploys`, in the clone bin/sdlc mounted as the working directory."""
    root = Path.cwd()
    if word == "deploys":
        print("yes" if tool_sdlc(root).get("deploy") is not None else "no")
        return CLEAN
    args = parser().parse_args(argv)
    if args.resume is not None:
        raise CannotRunError(f"{word} starts a hotfix, and --resume carries one on")
    try:
        asked = asked_of(args)
        if word == "guard":
            found, resumed = guard(asked, root)
        else:
            path = root / CHANGELOG
            path.write_text(with_entry(path.read_text(), asked))
            return CLEAN
    except RefusedError as exc:
        print(f"sdlc {COMMAND}: REFUSED: {exc}", file=sys.stderr)
        return FOUND
    lines = sum(c.lines or 0 for c in found)
    print(f"branch\t{asked.branch}")
    print(f"subject\t{asked.message}")
    if asked.trailer:
        print(f"trailer\t{asked.trailer}")
    print(f"size\t{lines} lines in {len(found)} files")
    if resumed:
        print("start\tpr")  # committed and pushed already: bin/sdlc starts at the PR
    return CLEAN


HOST_WORDS = ("guard", "changelog", "deploys")


def main(argv: Sequence[str]) -> int:
    argv = list(argv)
    if argv[:1] and argv[0] in HOST_WORDS:
        return host(argv[0], argv[1:])
    args = parser().parse_args(argv)
    try:
        asked_of(args)  # a bad argument is a 2, a missing item a 1, before any step plans or runs
    except RefusedError as exc:
        print(f"sdlc {COMMAND}: REFUSED: {exc}", file=sys.stderr)
        return FOUND
    return _runner.main(COMMAND, argv, STEPS, args)
