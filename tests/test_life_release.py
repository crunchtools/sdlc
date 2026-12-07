#!/usr/bin/env python3
"""`sdlc release` (sdlc_jobs/life/release.py) must derive, cut, merge and verify, and say 0, 1 or 2.

Pins the version derivation (R1 bump, the tag HEAD is behind, no tag, nothing new), the strict
origin parse, each preflight refusal, the Desk lease, the dispatch's one run, the App's release
PR and its
required checks, the pinned squash merge, --resume, and the image step's tag, Release, digest and
signature checks. The forge is a FakeGitHub, git, the Desk, the registry and cosign are replaced
module attributes, and time is a fake clock; nothing reaches the network. Every name is a reserved
example (crunchtools/demo, https://desk.example.org).

Run: tests/test_life_release.py   (needs python3 only)
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import types
import urllib.parse
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fake_github import FakeGitHub

from sdlc_jobs import _bump, _core, _prs
from sdlc_jobs._github import APP_LOGIN, Api, ApiError
from sdlc_jobs.life import _hosts, release

REPO = "crunchtools/demo"
R = f"/repos/{REPO}"
DESK = "https://desk.example.org"
DESK_CREDENTIAL = "desk-example-token"
HEAD = "a" * 40  # this clone's HEAD, and origin's
PR_HEAD = "b" * 40  # the release PR's head
MERGE = "c" * 40  # the squash commit
TREE = "1" * 40  # the tree the release PR's head and its merge both hold
PARENT = "9" * 40  # the commit the App's cut sits on
NOW = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)
CREATED = "2026-12-04T11:59:00Z"  # a run made just now
ORIGINAL = "2026-12-04T11:00:00Z"  # a run made before the dispatch
CI = ".github/workflows/ci.yml"
DIGEST = "sha256:" + "d" * 64
CHECK = "sdlc / check"
PYPROJECT = '[project]\nname = "demo"\nversion = "1.2.3"\n'
CHANGELOG = "# Changelog\n\n## [Unreleased]\n\n### Fixed\n- x\n\n## [1.2.3] - 2026-01-01\n\n- old\n"
FILES = {"pyproject.toml": PYPROJECT, "CHANGELOG.md": CHANGELOG}


def api_error(method: str, path: str, status: int) -> Callable[[object], None]:
    def fail(_body: object) -> None:
        raise ApiError(method, path, status, "fake")

    return fail


def pull(number: int = 7, version: str = "1.2.4", *, state: str = "open", **over: Any) -> dict:
    """A release PR as the App opens it; `over` replaces top-level keys."""
    merged = state == "merged"
    found = {
        "number": number,
        "state": "closed" if merged else "open",
        "merged_at": "2026-12-04T00:00:00Z" if merged else None,
        "merge_commit_sha": MERGE if merged else None,
        "html_url": f"https://github.com/{REPO}/pull/{number}",
        "user": {"login": APP_LOGIN},
        "head": {"ref": f"ashigaru/release-{version}", "sha": PR_HEAD, "repo": {"full_name": REPO}},
        "base": {"ref": "main"},
        "draft": False,
        "labels": [],
    }
    return found | over


def ci_run(number: int, event: str, sha: str, created: str = CREATED) -> dict:
    """A run of ci.yml as the forge lists it."""
    return {
        "id": number,
        "event": event,
        "head_sha": sha,
        "path": CI,
        "created_at": created,
        "html_url": f"https://github.com/{REPO}/actions/runs/{number}",
    }


class Forge(FakeGitHub):
    """A FakeGitHub that carries the mutable state its callable routes read."""

    st: dict[str, Any]


def forge(**knobs: Any) -> Forge:
    """A forge where HEAD is a fix ahead of v1.2.3. `api.st` is its mutable state.

    tags: {tag: (compare status, commit messages)}; pulls: what the pulls list holds;
    checks: the release PR head's check-runs; spawn: runs a dispatch starts; late: subjects
    on main that the release PR lacks; merge_status: the PUT merge's refusal, if any;
    conclusion: how the dispatch's run ends; who, committer, seal: the release PR head's
    author, committer and signature verification; parent_on: how its parent compares to main.
    """
    tags = knobs.get("tags")
    pulls = knobs.get("pulls")
    checks = knobs.get("checks")
    spawn = knobs.get("spawn", 1)
    conclusion = knobs.get("conclusion", "success")
    late = knobs.get("late")
    merge_status = knobs.get("merge_status")
    needs = knobs.get("needs", [{"context": CHECK}])
    who = knobs.get("who", APP_LOGIN)
    reviews = knobs.get("reviews", [])
    tags = {"v1.2.3": ("ahead", ["fix: x"])} if tags is None else tags
    st: dict[str, Any] = {
        "pulls": list(pulls or []),
        "runs": [],
        "posts": [],
        "merges": [],
        "checks": [{"name": CHECK, "status": "completed", "conclusion": "success"}]
        if checks is None
        else checks,
    }

    def open_pr_on_dispatch(body: Any) -> None:
        st["posts"].append(body)
        for i in range(spawn):
            st["runs"].append(
                ci_run(
                    100 + i,
                    knobs.get("run_event", "workflow_dispatch"),
                    knobs.get("run_sha", HEAD),
                    knobs.get("run_created", CREATED),
                )
            )
        if not st["pulls"] and spawn:
            st["pulls"].append(pull())

    def merge(body: Any) -> dict:
        if merge_status is not None:
            raise ApiError("PUT", f"{R}/pulls/7/merge", merge_status, "not mergeable")
        st["merges"].append(body)
        st["pulls"][:] = [pull(state="merged")]
        return {"merged": True}

    def tag_ref(body: Any) -> dict:
        if not any(p.get("merged_at") for p in st["pulls"]):
            api_error("GET", "", 404)(body)
        return {"object": {"type": "commit", "sha": st["tag_sha"]}}

    st["tag_sha"] = MERGE
    routes: dict[tuple[str, str], Any] = {
        ("GET", R): {"full_name": REPO, "default_branch": "main"},
        ("GET", f"{R}/tags"): [{"name": t} for t in tags],
        ("GET", f"{R}/branches/main"): {
            "commit": {"sha": HEAD},
            "protection": {"required_status_checks": {"contexts": []}},
        },
        ("GET", f"{R}/rules/branches/main"): [
            {
                "type": "required_status_checks",
                "parameters": {"required_status_checks": needs},
            }
        ],
        ("GET", f"{R}/pulls"): lambda _b: st["pulls"],
        ("GET", f"{R}/pulls/7"): lambda _b: (
            pull(state="merged")
            if knobs.get("readback_merged")
            else st["pulls"][0]
            if st["pulls"]
            else pull()
        ),
        ("GET", f"{R}/pulls/7/reviews"): reviews,
        ("GET", f"{R}/commits/{PR_HEAD}"): {
            "author": {"login": who},
            "committer": {"login": knobs.get("committer", who)},
            "commit": {"verification": knobs.get("seal", {"verified": True, "reason": "valid"})},
        },
        ("GET", f"{R}/git/commits/{PR_HEAD}"): {"tree": {"sha": TREE}},
        ("GET", f"{R}/git/commits/{MERGE}"): {"tree": {"sha": knobs.get("merge_tree", TREE)}},
        ("PUT", f"{R}/pulls/7/merge"): merge,
        ("GET", f"{R}/commits/{PR_HEAD}/check-runs"): lambda _b: {"check_runs": st["checks"]},
        ("GET", f"{R}/commits/{PR_HEAD}/status"): {"statuses": []},
        ("GET", f"{R}/actions/workflows/ci.yml/runs?event=workflow_dispatch*"): lambda _b: {
            "workflow_runs": st["runs"]
        },
        ("GET", f"{R}/actions/workflows/ci.yml/runs?event=push*"): {
            "workflow_runs": [ci_run(200, "push", MERGE)]
        },
        ("POST", f"{R}/actions/workflows/ci.yml/dispatches"): open_pr_on_dispatch,
        ("GET", f"{R}/actions/runs/100"): lambda _b: {
            "status": "completed",
            "conclusion": conclusion,
        },
        ("GET", f"{R}/actions/runs/100/jobs"): {
            "jobs": [
                {"name": "build", "conclusion": "failure"},
                {"name": "lint", "conclusion": "success"},
            ]
        },
        ("GET", f"{R}/actions/runs/200"): {"status": "completed", "conclusion": "success"},
        ("GET", f"{R}/git/ref/tags/v1.2.4"): tag_ref,
        ("GET", f"{R}/releases/tags/v1.2.4"): {"tag_name": "v1.2.4"},
        ("GET", f"{R}/compare/main...{PARENT}"): {"status": knobs.get("parent_on", "identical")},
        ("GET", f"{R}/compare/main...{PR_HEAD}"): {"status": "diverged" if late else "ahead"},
        ("GET", f"{R}/compare/{PR_HEAD}...main"): {
            "status": "behind",
            "commits": [{"commit": {"message": f"{s}\n\nbody"}} for s in late or []],
        },
    }
    for tag, (status, messages) in tags.items():
        routes[("GET", f"{R}/compare/{tag}...{HEAD}")] = {
            "status": status,
            "commits": [{"commit": {"message": m}} for m in messages],
        }
    api = Forge(routes)
    api.st = st
    return api


class Img:
    def __init__(self, ref: str) -> None:
        self.ref = ref


def cut_of(parent: str | None) -> Callable[..., str | None]:
    """A `_prs.release_of` that answers `parent`, or says why it gates when that is None."""

    def release_of(*_args: Any) -> str | None:
        if parent is None:
            print("gates: the head is not exactly the release of 1.2.4: gating")
        return parent

    return release_of


def fake_desk(post: Any = None, listing: Any = None) -> FakeGitHub:
    """The Desk's REST API: POST /v1/releases answers `post` (or raises it), GET lists leases."""
    return FakeGitHub({("POST", "/v1/releases"): post or {}, ("GET", "/v1/releases"): listing})


def fake_git(knobs: dict[str, Any]) -> Callable[..., str | None]:
    """`release.git` for a clone with this origin, branch, HEAD and tree of files."""
    origin = knobs.get("origin", f"https://github.com/{REPO}.git")
    branch = knobs.get("branch", "main")
    head = knobs.get("head", HEAD)
    texts = FILES if knobs.get("files") is None else knobs["files"]

    def git(*args: str) -> str | None:
        if args == ("remote", "get-url", "origin"):
            return origin + "\n"
        if args == ("rev-parse", "HEAD"):
            return head + "\n"
        if args == ("symbolic-ref", "--quiet", "--short", "HEAD"):
            return branch + "\n"
        if args[0] == "show":
            return texts.get(args[1].removeprefix("HEAD:"))
        if args[:3] == ("ls-tree", "--name-only", "HEAD"):
            return "".join(f"{p}\n" for p in sorted(texts) if p.startswith(args[3]))
        return None

    return git


def drive(api: FakeGitHub, argv: list[str] | None = None, **knobs: Any) -> tuple[int, str]:
    """Run the release's steps (or the one `only`) against the fakes; (exit code, output).

    knobs: only, origin, branch, head, files, env, desk_url, desk (a fake_desk), digests,
    is_signed, signer (the one key that verifies), imgs.
    """
    argv = [] if argv is None else argv
    only = knobs.get("only")
    seen = knobs.get("digests") or {}
    desk_api = knobs.get("desk") or fake_desk(ApiError("POST", "/v1/releases", 0, "no fake desk"))

    def desk(url: str, token: str) -> tuple[Api, str]:
        assert url == knobs.get("desk_url") and token == DESK_CREDENTIAL
        return desk_api, urllib.parse.urlsplit(url).path.rstrip("/")

    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    fakes = {
        "connect": lambda _run: api,
        "git": fake_git(knobs),
        "desk": desk,
        "digest_of": lambda ref: seen.get(ref, DIGEST),
        "signed": lambda _ref, key: (
            knobs.get("is_signed", True) and key == knobs.get("signer", key)
        ),
        "ENV": knobs.get("env") or {},
        "TIMER": (lambda: now[0], sleep),
        "today": lambda: "2026-12-04",
        "now": lambda: NOW,
        "images": lambda _root, _repo: knobs.get("imgs") or [],
        "RETRY": release.Retry(sleep=sleep),
    }
    saved = {name: getattr(release, name) for name in fakes}
    saved_load = release._hosts.load
    saved_cut = release._prs.release_of
    release._KNOWN.clear()
    out = io.StringIO()
    try:
        for name, value in fakes.items():
            setattr(release, name, value)
        release._hosts.load = lambda: _hosts.Hosts(desk_url=knobs.get("desk_url"))
        if not knobs.get("real_cut"):
            release._prs.release_of = cut_of(knobs.get("cut", PARENT))
        args = release.parser().parse_args(argv)
        with tempfile.TemporaryDirectory() as scratch:
            (Path(scratch) / "desk").write_text(DESK_CREDENTIAL + "\n")
            run = release._runner.Run(
                "release", argv, until=args.until, out=out, secrets_root=Path(scratch)
            )
            code = release._runner.run_steps(run, release.STEPS, only=only)
        return code, out.getvalue()
    finally:
        for name, value in saved.items():
            setattr(release, name, value)
        release._hosts.load = saved_load
        release._prs.release_of = saved_cut
        release._KNOWN.clear()


def expect(outcome: tuple[int, str], code: int, *phrases: str) -> str:
    got, text = outcome
    assert got == code, f"exit {got}, wanted {code}:\n{text}"
    for phrase in phrases:
        assert phrase in text, f"{phrase!r} not in:\n{text}"
    return text


def raises(exc_type: type[BaseException], fn: Callable[[], object]) -> str:
    try:
        fn()
    except exc_type as exc:
        return str(exc)
    raise AssertionError(f"{exc_type.__name__} was not raised")


# --- version derivation -------------------------------------------------------


def test_bump_levels() -> None:
    assert release.bump("1.2.3", ["fix: x"]) == "1.2.4"
    assert release.bump("1.2.3", ["docs: y", "chore(ci): z"]) == "1.2.4"
    assert release.bump("1.2.3", ["fix: x", "feat(api): y"]) == "1.3.0"
    assert release.bump("1.2.3", ["feat!: x", "feat: y"]) == "2.0.0"
    assert release.bump("1.2.3", ["fix(api)!: x"]) == "2.0.0"
    assert release.bump("1.2.3", ["fix: x\n\nBREAKING CHANGE: gone"]) == "2.0.0"
    assert release.bump("1.2.3", ["fix: x\n\nBREAKING-CHANGE: gone"]) == "2.0.0"


def test_bump_breaking_below_one_is_minor() -> None:
    assert release.bump("0.3.1", ["feat!: x"]) == "0.4.0"
    assert release.bump("0.3.1", ["fix: x\n\nBREAKING CHANGE: gone"]) == "0.4.0"
    assert release.bump("0.3.1", ["feat: x"]) == "0.4.0"
    assert release.bump("0.3.1", ["fix: x"]) == "0.3.2"


def test_bump_never_below_what_the_notes_ask() -> None:
    assert release.bump("1.2.3", ["fix: x"], release._BREAKS) == "2.0.0"
    assert release.bump("1.2.3", ["fix: x"], release._FEATURE) == "1.3.0"
    assert release.bump("0.3.1", ["fix: x"], release._BREAKS) == "0.4.0"
    assert release.bump("1.2.3", ["feat!: x"], release._PATCH) == "2.0.0"


def test_notes_ask_major_for_removed_or_breaking_and_minor_for_added() -> None:
    assert release.noted({"Removed": ["- the --old flag"]}) == release._BREAKS
    assert release.noted({"Changed": ["- **BREAKING**: config moved"]}) == release._BREAKS
    assert release.noted({"Added": ["- a flag"], "Fixed": ["- x"]}) == release._FEATURE
    assert release.noted({"Fixed": ["- x"], "Removed": []}) == release._PATCH


def notes(*sections: str) -> dict[str, str]:
    """FILES with these `### Section` entries under Unreleased."""
    body = "".join(f"### {k}\n- {k.lower()} entry\n\n" for k in sections)
    log = f"# Changelog\n\n## [Unreleased]\n\n{body}## [1.2.3] - 2026-01-01\n\n- old\n"
    return {**FILES, "CHANGELOG.md": log}


def test_derived_version_is_major_for_a_pending_removed_entry() -> None:
    expect(drive(forge(), only="identify", files=notes("Fixed", "Removed")), 0, "demo 2.0.0")


def test_derived_version_is_major_for_a_removed_fragment() -> None:
    files = {**FILES, "changelog.d/a1.md": "Removed\nThe --old flag; use --new.\n"}
    expect(drive(forge(), only="identify", files=files), 0, "demo 2.0.0")


def test_derived_version_is_minor_for_a_pending_added_entry() -> None:
    expect(drive(forge(), only="identify", files=notes("Added")), 0, "demo 1.3.0")


def test_derived_version_is_minor_for_a_removal_before_one() -> None:
    files = notes("Removed")
    files["CHANGELOG.md"] = files["CHANGELOG.md"].replace("1.2.3", "0.3.1")
    api = forge(tags={"v0.3.1": ("ahead", ["fix: x"])})
    expect(drive(api, only="identify", files=files), 0, "demo 0.4.0")


def test_derived_version_skips_a_tag_head_is_not_ahead_of() -> None:
    api = forge(
        tags={"v1.2.3": ("diverged", ["fix: nope"]), "v1.2.0": ("ahead", ["fix: a", "feat: b"])}
    )
    expect(drive(api, only="identify"), 0, "crunchtools/demo 1.3.0")


def test_derived_version_from_the_newest_tag_behind_head() -> None:
    expect(drive(forge(), only="identify"), 0, f"crunchtools/demo 1.2.4, from main at {HEAD[:12]}")


def test_no_tag_asks_for_a_version() -> None:
    expect(drive(forge(tags={}), only="identify"), 1, "--version")


def test_no_tag_behind_head_asks_for_a_version() -> None:
    expect(drive(forge(tags={"v1.2.3": ("diverged", [])}), only="identify"), 1, "--version")


def test_nothing_since_the_tag_is_nothing_to_release() -> None:
    expect(
        drive(forge(tags={"v1.2.3": ("identical", [])}), only="identify"), 1, "nothing to release"
    )


def test_version_flag_skips_derivation() -> None:
    api = forge(tags={})
    expect(drive(api, ["--version", "3.0.0"], only="identify"), 0, "crunchtools/demo 3.0.0")


# --- origin parsing -----------------------------------------------------------


def test_origin_forms_accepted() -> None:
    for url in (
        f"https://github.com/{REPO}",
        f"https://github.com/{REPO}.git",
        f"https://github.com/{REPO}/",
        f"git@github.com:{REPO}.git",
        f"ssh://git@github.com/{REPO}.git",
    ):
        expect(drive(forge(), only="identify", origin=url), 0, "crunchtools/demo 1.2.4")


def test_origin_forms_refused() -> None:
    for url in (
        "https://gitlab.com/crunchtools/demo",
        f"https://github.com/{REPO}/extra",
        "http://github.com/crunchtools/demo",
        "git@github.com.evil.example:crunchtools/demo",
        "",
    ):
        expect(drive(forge(), only="identify", origin=url), 2, "origin is not github.com")


def test_repo_that_does_not_resolve_cannot_run() -> None:
    api = forge()
    del api.routes[("GET", R)]
    expect(drive(api, only="identify"), 2, "does not resolve")


def test_repo_github_names_differently_cannot_run() -> None:
    api = forge()
    api.routes[("GET", R)] = {"full_name": "crunchtools/other", "default_branch": "main"}
    expect(drive(api, only="identify"), 2, "not that repo")


# --- preflight and identify refusals -------------------------------------------


def test_preflight_passes_and_names_what_moves() -> None:
    expect(drive(forge(), only="preflight"), 0, "1.2.4 moves CHANGELOG.md, pyproject.toml")


def test_preflight_off_the_default_branch() -> None:
    expect(drive(forge(), only="preflight", branch="wip"), 1, "cut from main", "on wip")


def test_preflight_detached_head() -> None:
    expect(drive(forge(), only="preflight", branch=""), 1, "no branch")


def test_preflight_head_behind_origin() -> None:
    api = forge()
    api.routes[("GET", f"{R}/branches/main")] = {"commit": {"sha": "9" * 40}}
    expect(drive(api, only="preflight"), 1, "git pull")


def test_preflight_version_not_newer_than_newest_tag() -> None:
    for version in ("1.2.3", "1.0.0"):
        expect(
            drive(forge(), ["--version", version], only="preflight"),
            1,
            "not newer than the newest tag, v1.2.3",
        )


def test_preflight_empty_unreleased() -> None:
    log = "# Changelog\n\n## [Unreleased]\n\n## [1.2.3] - 2026-01-01\n\n- old\n"
    files = {"pyproject.toml": PYPROJECT, "CHANGELOG.md": log}
    expect(drive(forge(), only="preflight", files=files), 1, "cannot be made", "nothing under")


def test_preflight_without_a_changelog() -> None:
    expect(
        drive(forge(), only="preflight", files={"pyproject.toml": PYPROJECT}), 1, "no CHANGELOG.md"
    )


def test_preflight_refuses_a_minor_that_removes_before_dispatch() -> None:
    api = forge()
    text = expect(
        drive(api, ["--version", "1.3.0"], files=notes("Removed")),
        1,
        "R4: 1.3.0 removes something but is not a breaking release after 1.2.3",
        "release 2.0.0 instead",
    )
    assert "== lease" not in text and "== dispatch" not in text, text
    assert api.st["posts"] == [], api.st["posts"]


def test_preflight_passes_the_major_it_derives_for_a_removal() -> None:
    expect(drive(forge(), only="preflight", files=notes("Removed")), 0, "2.0.0 moves CHANGELOG.md")


def test_preflight_refuses_a_removed_fragment_on_a_minor() -> None:
    files = {**FILES, "changelog.d/a1.md": "Removed\nThe --old flag; use --new.\n"}
    expect(
        drive(forge(), ["--version", "1.3.0"], only="preflight", files=files),
        1,
        "R4:",
        "--version 2.0.0",
    )


def test_preflight_refuses_an_unending_deprecation_without_a_version_to_try() -> None:
    files = {**FILES}
    files["CHANGELOG.md"] = CHANGELOG.replace("### Fixed\n- x", "### Deprecated\n- the --old flag")
    text = expect(drive(forge(), only="preflight", files=files), 1, "R4: deprecation names no")
    assert "instead" not in text, text


def test_release_imports_without_json5() -> None:
    # Preflight reads R4 from the constitution; the release runtime has no json5.
    root = Path(__file__).resolve().parent.parent
    code = f"import sys; sys.modules['json5'] = None; sys.path.insert(0, {str(root)!r}); "
    code += "import sdlc_jobs.life.release"
    done = subprocess.run(
        [sys.executable, "-I", "-c", code], check=False, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr


def test_agent_without_an_item_is_refused() -> None:
    expect(drive(forge(), only="identify", env={"JOSUI_NAME": "vertex1"}), 1, "--item aN")


def test_agent_with_an_item_passes() -> None:
    expect(drive(forge(), ["--item", "a12"], only="identify", env={"JOSUI_NAME": "vertex1"}), 0)


def test_bad_arguments_cannot_run() -> None:
    for argv in (["--version", "1.2"], ["--item", "x1"], ["--includes", "zz"]):
        expect(drive(forge(), argv, only="identify"), 2, "wants")
        raises(release.CannotRunError, lambda argv=argv: release.main(argv))


# --- lease --------------------------------------------------------------------


def lease(desk: FakeGitHub, argv: list[str] | None = None) -> tuple[int, str]:
    return drive(
        forge(), ["--item", "a7"] if argv is None else argv, only="lease", desk_url=DESK, desk=desk
    )


def conflict(detail: str = "in flight") -> ApiError:
    return ApiError("POST", "/v1/releases", 409, detail)


def test_no_desk_is_unleased() -> None:
    expect(drive(forge(), only="lease"), 0, "UNLEASED: the Desk will adopt this release")


def test_lease_created() -> None:
    desk = fake_desk()
    expect(lease(desk), 0, "leased crunchtools/demo 1.2.4")
    assert desk.made("POST") == [
        ("POST", "/v1/releases", {"repo": REPO, "version": "1.2.4", "item": "a7"})
    ]


def test_lease_without_an_item_sends_none() -> None:
    desk = fake_desk()
    expect(lease(desk, []), 0)
    assert desk.made("POST")[0][2] == {"repo": REPO, "version": "1.2.4"}


def test_lease_held_by_another_version() -> None:
    listing = [{"repo": REPO, "version": "1.9.9", "item": "a7", "ended_at": None}]
    expect(lease(fake_desk(conflict(), listing)), 1, "holds another release's lease")


def test_lease_in_flight_but_ours() -> None:
    listing = [{"repo": REPO, "version": "1.2.4", "item": "a7"}]
    expect(lease(fake_desk(conflict(), listing)), 0, "already this release's")


def test_lease_in_flight_but_ended_is_not_ours() -> None:
    listing = [{"repo": REPO, "version": "1.2.4", "item": "a7", "ended_at": "2026-12-03"}]
    expect(lease(fake_desk(conflict(), listing)), 1, "holds another release's lease")


def test_lease_in_flight_for_another_item_is_not_ours() -> None:
    listing = [{"repo": REPO, "version": "1.2.4", "item": "a8"}]
    expect(lease(fake_desk(conflict(), listing)), 1, "holds another release's lease")


def test_lease_listing_that_is_not_a_list_cannot_run() -> None:
    expect(lease(fake_desk(conflict(), {"oops": 1})), 2, "not a list of leases")


def test_lease_refused_or_unanswered_cannot_run() -> None:
    for status in (0, 401, 403, 500):
        failure = ApiError("POST", "/v1/releases", status, "no")
        expect(lease(fake_desk(failure)), 2, "would not lease")


def test_desk_refuses_http() -> None:
    msg = raises(release.CannotRunError, lambda: release.desk("http://desk.example.org", "t"))
    assert "https only" in msg


def test_desk_returns_the_path_prefix() -> None:
    _api, base = release.desk(f"{DESK}/prefix/", "t")
    assert base == "/prefix"
    assert release.desk(DESK, "t")[1] == ""


def test_lease_posts_under_the_desk_path_prefix() -> None:
    desk = FakeGitHub({("POST", "/prefix/v1/releases"): {}})
    expect(drive(forge(), only="lease", desk_url=f"{DESK}/prefix", desk=desk), 0, "leased")
    assert desk.made("POST")[0][1] == "/prefix/v1/releases"


# --- dispatch -----------------------------------------------------------------


def test_dispatch_one_run_succeeds() -> None:
    api = forge()
    expect(
        drive(api, ["--item", "a7", "--includes", "a8,a9"], only="dispatch"),
        0,
        "dispatch run:",
        "/actions/runs/100",
    )
    assert api.st["posts"] == [
        {"ref": "main", "inputs": {"version": "1.2.4", "item": "a7", "includes": "a8,a9"}}
    ]


def test_dispatch_two_new_runs_is_ambiguous() -> None:
    expect(drive(forge(spawn=2), only="dispatch"), 2, "2 runs could be the dispatch run")


def test_dispatch_run_that_never_appears() -> None:
    api = forge(spawn=0)
    expect(drive(api, only="dispatch"), 2, "waited 300s for the dispatch run", "never came")


def test_dispatch_failed_run_names_the_job() -> None:
    expect(
        drive(forge(conclusion="failure"), only="dispatch"),
        1,
        "dispatch run ended failure",
        "build (failure)",
    )


def statuses(api: FakeGitHub, *phases: tuple[str, int]) -> list[int]:
    """Run 100 reports each (status, polls) in turn, then completes; the count of polls so far."""
    asked = [0]

    def report(_body: object) -> dict:
        asked[0] += 1
        seen = 0
        for status, polls in phases:
            seen += polls
            if asked[0] <= seen:
                return {"status": status}
        return {"status": "completed", "conclusion": "success"}

    api.routes[("GET", f"{R}/actions/runs/100")] = report
    return asked


def test_dispatch_run_in_progress_past_1800s_is_still_waited_on() -> None:
    api = forge()
    every = release.WAITS["dispatch"][1]
    polls = int(3000 / every)  # fifty minutes, as a trentina check takes
    asked = statuses(api, ("queued", 3), ("in_progress", polls))
    expect(drive(api, only="dispatch"), 0, "dispatch run:", "/actions/runs/100")
    assert asked[0] == 3 + polls + 1
    assert (asked[0] - 1) * every > release.WAITS["dispatch"][0]


def test_dispatch_run_that_stays_queued_times_out_on_starting() -> None:
    api = forge()
    statuses(api, ("queued", 10**6))
    text = expect(
        drive(api, only="dispatch"),
        2,
        "waited 1800s for the dispatch run to start",
        "stayed queued",
    )
    assert "in progress" not in text


def test_dispatch_run_in_progress_too_long_times_out_on_finishing() -> None:
    api = forge()
    statuses(api, ("in_progress", 10**6))
    expect(
        drive(api, only="dispatch"),
        2,
        "waited 7200s for the dispatch run to finish while it was in progress",
    )


def test_dispatch_ignores_runs_that_were_there_before() -> None:
    api = forge()
    api.st["runs"].append({"id": 99, "html_url": "old"})
    expect(drive(api, only="dispatch"), 0, "/actions/runs/100")


# --- pr -----------------------------------------------------------------------


def test_pr_passes_when_every_required_check_passed() -> None:
    expect(drive(forge(pulls=[pull()]), only="pr"), 0, "release PR:", f"passed on {PR_HEAD[:12]}")


def test_pr_not_opened_by_the_app() -> None:
    mallory = pull(user={"login": "mallory"})
    expect(drive(forge(pulls=[mallory]), only="pr"), 1, "'mallory'", APP_LOGIN)


def test_pr_required_check_failed() -> None:
    checks = [{"name": CHECK, "status": "completed", "conclusion": "failure"}]
    text = expect(drive(forge(pulls=[pull()], checks=checks), only="pr"), 1, CHECK)
    # shlex quotes the `#`; the shell reads the quoted word as the same argument
    assert f"resume: sdlc release --resume '{REPO}#7'" in text


def test_pr_checks_pending_forever() -> None:
    checks = [{"name": CHECK, "status": "in_progress"}]
    expect(
        drive(forge(pulls=[pull()], checks=checks), only="pr"), 2, "waited 3600s", "required checks"
    )


def test_pr_required_check_that_never_reported_is_pending() -> None:
    expect(drive(forge(pulls=[pull()], checks=[]), only="pr"), 2, "waited 3600s")


def test_pr_with_no_required_checks_is_refused() -> None:
    api = forge(pulls=[pull()])
    api.routes[("GET", f"{R}/rules/branches/main")] = []
    expect(drive(api, only="pr"), 1, "requires no checks")


def test_pr_missing_after_dispatch() -> None:
    expect(drive(forge(), only="pr"), 1, "no open release PR")


def test_pr_closed_unmerged_is_a_cut_to_do_again() -> None:
    abandoned = pull() | {"state": "closed"}
    api = forge(pulls=[abandoned])
    text = expect(drive(api, only="preflight"), 0, "== preflight\n")
    assert "already done" not in text
    expect(drive(api, only="pr"), 1, "no open release PR")


def test_two_open_release_prs_cannot_run() -> None:
    expect(drive(forge(pulls=[pull(7), pull(8)]), only="pr"), 2, "2 open release PRs")


# --- merged -------------------------------------------------------------------


def test_merge_is_a_squash_pinned_to_the_head_that_passed() -> None:
    api = forge(pulls=[pull()])
    expect(drive(api, only="merged"), 0, f"merged {REPO}#7 at {PR_HEAD[:12]}")
    assert api.st["merges"] == [{"merge_method": "squash", "sha": PR_HEAD}]


def test_merge_refused_when_main_moved_after_the_cut() -> None:
    api = forge(pulls=[pull()], late=["feat: late arrival", "fix: later"])
    text = expect(
        drive(api, only="merged"),
        1,
        "main moved after the release was cut",
        "feat: late arrival; fix: later",
    )
    assert "cut 1.2.4 again" in text and api.st["merges"] == []


def test_merge_answered_409_is_a_refusal() -> None:
    for status in (405, 409):
        expect(
            drive(forge(pulls=[pull()], merge_status=status), only="merged"), 1, "would not merge"
        )


def test_merge_other_error_cannot_run() -> None:
    expect(drive(forge(pulls=[pull()], merge_status=500), only="merged"), 2, "HTTP 500")


def test_merge_waits_on_failed_checks_first() -> None:
    checks = [{"name": CHECK, "status": "completed", "conclusion": "failure"}]
    api = forge(pulls=[pull()], checks=checks)
    expect(drive(api, only="merged"), 1, CHECK)
    assert api.st["merges"] == []


# --- resume -------------------------------------------------------------------


def test_resume_takes_the_version_from_the_pr() -> None:
    api = forge(pulls=[pull(7, "1.5.0")])
    expect(drive(api, ["--resume", f"{REPO}#7"], only="identify"), 0, "crunchtools/demo 1.5.0")
    assert not api.made("GET", "*/tags*") and not api.made("GET", "*/compare/*")


def test_resume_version_flag_must_agree() -> None:
    api = forge(pulls=[pull(7, "1.5.0")])
    expect(
        drive(api, ["--resume", f"{REPO}#7", "--version", "1.6.0"], only="identify"),
        2,
        "releases 1.5.0",
    )


def test_resume_pr_not_on_a_release_branch() -> None:
    api = forge(
        pulls=[pull(7, head={"ref": "feature/x", "sha": PR_HEAD, "repo": {"full_name": REPO}})]
    )
    expect(
        drive(api, ["--resume", f"{REPO}#7"], only="identify"),
        1,
        "not on an ashigaru/release-X.Y.Z branch",
    )


def test_resume_pr_not_by_the_app() -> None:
    api = forge(pulls=[pull(7, user={"login": "mallory"})])
    expect(drive(api, ["--resume", f"{REPO}#7"], only="identify"), 1, "'mallory'")


def test_resume_for_another_repo_cannot_run() -> None:
    expect(
        drive(forge(), ["--resume", "crunchtools/other#7"], only="identify"),
        2,
        "names crunchtools/other",
    )


def test_resume_must_be_exact() -> None:
    expect(drive(forge(), ["--resume", "7"], only="identify"), 2, "owner/repo#N")


def test_resume_of_a_merged_release_skips_to_the_image() -> None:
    api = forge(pulls=[pull(7, state="merged")])
    outcome = drive(api, ["--resume", f"{REPO}#7"], imgs=[Img("ghcr.io/crunchtools/demo")])
    text = expect(outcome, 0)
    for step in ("preflight", "lease", "dispatch", "pr", "merged"):
        assert f"== {step}: already done" in text, text
    assert "== image\n" in text
    last = json.loads(text.strip().splitlines()[-1])
    assert last == {
        "repo": REPO,
        "version": "1.2.4",
        "commit": MERGE,
        "digest": DIGEST,
        "release_pr": f"{REPO}#7",
    }
    assert not api.made("POST") and not api.made("PUT")


def test_full_run_from_nothing_to_a_published_image() -> None:
    api = forge()
    text = expect(drive(api, ["--item", "a7"], imgs=[Img("ghcr.io/crunchtools/demo")]), 0)
    for step in ("identify", "preflight", "lease", "dispatch", "pr", "merged", "image"):
        assert f"== {step}\n" in text, text
    assert json.loads(text.strip().splitlines()[-1])["digest"] == DIGEST
    assert api.st["merges"] == [{"merge_method": "squash", "sha": PR_HEAD}]


# --- image --------------------------------------------------------------------


def landed(**kw: Any) -> FakeGitHub:
    return forge(pulls=[pull(7, state="merged")], **kw)


def image(api: FakeGitHub, **kw: Any) -> tuple[int, str]:
    return drive(api, ["--resume", f"{REPO}#7"], only="image", **kw)


def test_image_verifies_and_prints_the_result() -> None:
    text = expect(
        image(landed(), imgs=[Img("ghcr.io/crunchtools/demo")]),
        0,
        f"demo:1.2.4 and latest are {DIGEST}, signed",
    )
    assert json.loads(text.strip().splitlines()[-1])["release_pr"] == f"{REPO}#7"


def test_image_tag_names_another_commit() -> None:
    api = landed()
    api.st["tag_sha"] = "e" * 40
    expect(image(api), 1, "v1.2.4 names " + "e" * 40, "not the merge commit")


def test_image_tag_missing() -> None:
    api = landed()
    api.routes[("GET", f"{R}/git/ref/tags/v1.2.4")] = api_error("GET", "", 404)
    expect(image(api), 1, "names nothing")


def test_image_annotated_tag_is_followed() -> None:
    api = landed()
    api.routes[("GET", f"{R}/git/ref/tags/v1.2.4")] = {"object": {"type": "tag", "sha": "f" * 40}}
    api.routes[("GET", f"{R}/git/tags/{'f' * 40}")] = {"object": {"type": "commit", "sha": MERGE}}
    expect(image(api), 0)


def test_image_missing_github_release() -> None:
    api = landed()
    api.routes[("GET", f"{R}/releases/tags/v1.2.4")] = api_error("GET", "", 404)
    expect(image(api), 1, "no GitHub Release for v1.2.4")


def test_image_push_run_never_appears() -> None:
    api = landed()
    api.routes[("GET", f"{R}/actions/workflows/ci.yml/runs?event=push*")] = {"workflow_runs": []}
    expect(image(api), 2, "waited 300s for the landing run")


def test_image_two_push_runs_on_the_merge_are_ambiguous() -> None:
    api = landed()
    pushes = {"workflow_runs": [ci_run(200, "push", MERGE), ci_run(201, "push", MERGE)]}
    api.routes[("GET", f"{R}/actions/workflows/ci.yml/runs?event=push*")] = pushes
    expect(image(api), 2, "2 runs could be the landing run")


def test_image_tag_push_run_on_the_merge_is_not_the_landing_run() -> None:
    api = landed()
    tag = ci_run(201, "push", MERGE) | {"head_branch": "v1.2.4", "conclusion": "success"}
    main = ci_run(200, "push", MERGE) | {"head_branch": "main"}
    pushes = {"workflow_runs": [tag, main]}
    api.routes[("GET", f"{R}/actions/workflows/ci.yml/runs?event=push*")] = pushes
    text = expect(image(api), 0, "landing run: ", "/actions/runs/200")
    assert "/actions/runs/201" not in text


def test_image_skipped_run_on_the_merge_is_not_the_landing_run() -> None:
    api = landed()
    skipped = ci_run(201, "push", MERGE) | {"conclusion": "skipped"}
    pushes = {"workflow_runs": [ci_run(200, "push", MERGE), skipped]}
    api.routes[("GET", f"{R}/actions/workflows/ci.yml/runs?event=push*")] = pushes
    expect(image(api), 0, "/actions/runs/200")


def test_image_push_run_failed() -> None:
    api = landed()
    api.routes[("GET", f"{R}/actions/runs/200")] = {"status": "completed", "conclusion": "failure"}
    api.routes[("GET", f"{R}/actions/runs/200/jobs")] = {
        "jobs": [{"name": "publish", "conclusion": "failure"}]
    }
    expect(image(api), 1, "landing run ended failure", "publish (failure)")


def test_image_latest_differs_from_the_version() -> None:
    ref = "ghcr.io/crunchtools/demo"
    digests = {f"{ref}:1.2.4": DIGEST, f"{ref}:latest": "sha256:" + "0" * 64}
    expect(
        image(landed(), imgs=[Img(ref)], digests=digests), 1, f"{ref}:latest is sha256:{'0' * 64}"
    )


def test_image_version_never_pushed() -> None:
    ref = "ghcr.io/crunchtools/demo"
    expect(image(landed(), imgs=[Img(ref)], digests={f"{ref}:1.2.4": None}), 1, "was never pushed")


def test_image_unsigned() -> None:
    expect(
        image(landed(), imgs=[Img("ghcr.io/crunchtools/demo")], is_signed=False),
        1,
        "does not verify against the fleet key",
    )


def test_image_sdlc_verifies_against_sdlc_key() -> None:
    # quay.io/crunchtools/sdlc is signed by sdlc's own key (scripts/self.sh), never the fleet's.
    ref = release.SDLC_IMAGE
    expect(image(landed(), imgs=[Img(ref)], signer=_core.SDLC_PUBLIC_KEY), 0, "signed")
    expect(
        image(landed(), imgs=[Img(ref)], signer=_core.FLEET_PUBLIC_KEY),
        1,
        "does not verify against sdlc's key",
    )


def test_image_other_repo_never_takes_sdlc_key() -> None:
    expect(
        image(landed(), imgs=[Img("quay.io/crunchtools/demo")], signer=_core.SDLC_PUBLIC_KEY),
        1,
        "does not verify against the fleet key",
    )


def test_sdlc_key_is_boot_keys() -> None:
    root = Path(__file__).resolve().parent.parent
    assert (root / "boot/keys/sdlc.pub").read_text() == _core.SDLC_PUBLIC_KEY


def test_image_repo_with_no_images_has_a_null_digest() -> None:
    text = expect(image(landed()), 0)
    last = json.loads(text.strip().splitlines()[-1])
    assert last["digest"] is None and last["version"] == "1.2.4"


def test_image_without_a_merged_pr() -> None:
    expect(drive(forge(), ["--version", "1.2.4"], only="image"), 1, "no merged release PR")


# --- the command ----------------------------------------------------------------


def run_main(argv: list[str]) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = release.main(argv)
    return code, out.getvalue()


def test_plan_lists_each_step_and_its_credentials() -> None:
    code, text = run_main(["--plan"])
    assert code == 0
    assert text.splitlines() == [
        "identify\tgithub,openbao",
        "preflight\tgithub,openbao",
        "lease\tgithub,desk,openbao",
        "dispatch\tgithub,openbao",
        "pr\tgithub,openbao",
        "merged\tgithub,openbao",
        "image\tgithub,openbao",
    ]


def test_plan_until_truncates() -> None:
    code, text = run_main(["--plan", "--until", "pr"])
    assert code == 0
    assert [line.split("\t")[0] for line in text.splitlines()] == [
        "identify",
        "preflight",
        "lease",
        "dispatch",
        "pr",
    ]


def test_until_stops_the_run_after_the_step() -> None:
    api = forge()
    text = expect(drive(api, ["--until", "lease"]), 0, "stopped after lease, as --until asked")
    assert "== dispatch" not in text


# --- what the second review found --------------------------------------------------


def test_a_tagged_version_is_already_cut() -> None:
    api = forge()
    api.routes[("GET", f"{R}/git/ref/tags/v1.2.3")] = {"object": {"type": "commit", "sha": HEAD}}
    text = expect(drive(api, ["--version", "1.2.3"]), 1, "STOPPED at preflight", "already cut")
    assert "== lease" not in text and not api.made("POST") and '{"repo"' not in text


def test_a_rerun_with_the_release_pr_open_names_the_resume() -> None:
    api = forge(pulls=[pull()])
    expect(drive(api), 1, "STOPPED at preflight", f"--resume {REPO}#7")
    assert not api.made("POST")


def test_resume_skips_preflight_lease_and_dispatch() -> None:
    api = forge(pulls=[pull()])
    text = expect(drive(api, ["--resume", f"{REPO}#7", "--until", "dispatch"]), 0)
    for step in ("preflight", "lease", "dispatch"):
        assert f"== {step}: already done" in text, text
    assert not api.made("POST")


def test_resume_of_a_pr_closed_unmerged_is_refused() -> None:
    api = forge(pulls=[pull() | {"state": "closed"}])
    expect(drive(api, ["--resume", f"{REPO}#7"], only="identify"), 1, "closed unmerged")


def test_commit_after_the_cut_by_someone_else_is_refused() -> None:
    for step in ("pr", "merged"):
        api = forge(pulls=[pull()], who="mallory")
        expect(drive(api, only=step), 1, "mallory", "not the App alone")
        assert not api.made("PUT")


def test_head_the_app_made_through_the_api_passes() -> None:
    # GitHub commits an App's API write as web-flow and signs it; that is the App's cut.
    api = forge(pulls=[pull()], committer="web-flow")
    expect(drive(api, only="pr"), 0, f"passed on {PR_HEAD[:12]}")


def test_human_author_committed_by_web_flow_is_refused() -> None:
    for step in ("pr", "merged"):
        api = forge(pulls=[pull()], who="mallory", committer="web-flow")
        expect(drive(api, only=step), 1, "mallory, web-flow", "not the App alone")
        assert not api.made("PUT")


def test_app_head_with_another_committer_is_refused() -> None:
    api = forge(pulls=[pull()], committer="mallory")
    expect(drive(api, only="pr"), 1, "mallory", "not the App alone")
    assert not api.made("PUT")


def test_head_without_a_valid_signature_is_refused() -> None:
    for committer in (APP_LOGIN, "web-flow"):
        for seal in ({"verified": False, "reason": "unsigned"}, {}):
            for step in ("pr", "merged"):
                api = forge(pulls=[pull()], committer=committer, seal=seal)
                expect(drive(api, only=step), 1, "no valid signature")
                assert not api.made("PUT")


def test_cut_on_a_commit_off_main_is_refused() -> None:
    # An exact cut on an unreviewed commit would squash that commit into the release.
    for status in ("ahead", "diverged"):
        for step in ("pr", "merged"):
            api = forge(pulls=[pull()], committer="web-flow", parent_on=status)
            expect(drive(api, only=step), 1, f"sits on {PARENT[:12]}", "not on main")
            assert not api.made("PUT")


def test_cut_on_a_parent_main_has_moved_past_passes_the_cut_check() -> None:
    # main moving after the cut is `moved`'s refusal, with its own message.
    expect(drive(forge(pulls=[pull()], parent_on="behind"), only="pr"), 0, "passed on")


def test_head_that_is_not_exactly_the_cut_is_refused() -> None:
    for step in ("pr", "merged"):
        api = forge(pulls=[pull()])
        expect(drive(api, only=step, cut=None), 1, "not exactly the App's cut of 1.2.4")
        assert not api.made("PUT")


def tree_entry(path: str, text: str) -> dict:
    return {"path": path, "mode": "100644", "type": "blob", "sha": _prs.blob_sha(text)}


def cut_forge(
    extra: dict[str, str] | None = None, fragments: dict[str, str] | None = None
) -> Forge:
    """A forge whose release PR's head is `release_edits` over its parent's tree, plus `extra`.

    `fragments` are changelog.d files in the parent's tree; the cut compiles and deletes
    them, and `extra` may put one back.
    """
    base_tree, head_tree, day = "2" * 40, "3" * 40, "2026-12-04"
    base_files = {**FILES, **(fragments or {})}
    edits = _bump.release_edits(base_files.get, "1.2.4", day, base_files)
    head_files = {
        **{k: v for k, v in base_files.items() if edits.get(k, "") is not None},
        **{k: v for k, v in edits.items() if v is not None},
        **(extra or {}),
    }
    api = forge(pulls=[pull()])
    api.routes |= {
        ("GET", f"{R}/git/commits/{PR_HEAD}"): {
            "parents": [{"sha": PARENT}],
            "committer": {"date": f"{day}T10:00:00Z"},
            "tree": {"sha": head_tree},
        },
        ("GET", f"{R}/git/commits/{PARENT}"): {"tree": {"sha": base_tree}},
        ("GET", f"{R}/git/trees/{base_tree}?recursive=1"): {
            "tree": [tree_entry(k, v) for k, v in base_files.items()]
        },
        ("GET", f"{R}/git/trees/{head_tree}?recursive=1"): {
            "tree": [tree_entry(k, v) for k, v in head_files.items()]
        },
    }
    for text in (*base_files.values(), *head_files.values()):
        body = {"encoding": "base64", "content": base64.b64encode(text.encode()).decode()}
        api.routes[("GET", f"{R}/git/blobs/{_prs.blob_sha(text)}")] = body
    return api


def test_the_real_cut_check_passes_the_apps_tree() -> None:
    expect(drive(cut_forge(), only="pr", real_cut=True), 0, "every required check passed")


FRAGMENTS = {
    "changelog.d/a.md": "Added\n- first\n",
    "changelog.d/b.md": "Fixed\n- second\n",
}


def test_the_real_cut_check_passes_a_cut_that_compiled_and_deleted_the_fragments() -> None:
    api = cut_forge(fragments=FRAGMENTS)
    head = api.routes[("GET", f"{R}/git/trees/{'3' * 40}?recursive=1")]["tree"]
    assert not any(e["path"].startswith("changelog.d/") for e in head)
    expect(drive(api, only="pr", real_cut=True), 0, "every required check passed")


def test_the_real_cut_check_refuses_a_cut_that_left_a_fragment_in_the_tree() -> None:
    api = cut_forge(fragments=FRAGMENTS, extra={"changelog.d/a.md": FRAGMENTS["changelog.d/a.md"]})
    expect(drive(api, only="pr", real_cut=True), 1, "not exactly the App's cut")


def test_the_real_cut_check_refuses_an_extra_file() -> None:
    api = cut_forge({"extra.txt": "hand-made\n"})
    expect(drive(api, only="pr", real_cut=True), 1, "not exactly the App's cut")


def test_pr_a_draft_is_refused() -> None:
    expect(drive(forge(pulls=[pull(draft=True)]), only="pr"), 1, "is a draft")


def test_pr_flagged_needs_human_is_refused() -> None:
    flagged = pull(labels=[{"name": "needs-human"}])
    expect(drive(forge(pulls=[flagged]), only="pr"), 1, "flagged needs-human")


def test_flags_match_the_desks() -> None:
    assert frozenset({"needs-human"}) == release.FLAGS


def review(login: str, state: str) -> dict:
    return {"user": {"login": login}, "state": state}


def test_pr_changes_requested_is_refused() -> None:
    reviews = [review("alice", "APPROVED"), review("alice", "CHANGES_REQUESTED")]
    expect(
        drive(forge(pulls=[pull()], reviews=reviews), only="pr"), 1, "changes requested by alice"
    )


def test_pr_changes_requested_then_approved_passes() -> None:
    reviews = [review("alice", "CHANGES_REQUESTED"), review("alice", "APPROVED")]
    expect(drive(forge(pulls=[pull()], reviews=reviews), only="pr"), 0)


def test_merge_405_where_the_pr_reads_back_merged_is_already_merged() -> None:
    api = forge(pulls=[pull()], merge_status=405, readback_merged=True)
    expect(drive(api, only="merged"), 0, f"{REPO}#7 was already merged")


def test_merge_405_where_the_pr_is_not_merged_is_refused() -> None:
    expect(drive(forge(pulls=[pull()], merge_status=405), only="merged"), 1, "would not merge")


def test_merge_tree_that_differs_from_the_head_is_refused() -> None:
    api = forge(pulls=[pull()], merge_tree="e" * 40)
    expect(drive(api, only="merged"), 1, "moved under the merge")


def test_image_merge_tree_that_differs_from_the_head_is_refused() -> None:
    expect(image(landed(merge_tree="e" * 40)), 1, "moved under the merge")


def test_dispatch_ignores_a_run_made_before_the_dispatch() -> None:
    api = forge(run_created=ORIGINAL)
    expect(drive(api, only="dispatch"), 2, "waited 300s for the dispatch run")


def test_dispatch_ignores_a_run_for_another_sha_or_event() -> None:
    for knobs in ({"run_sha": "f" * 40}, {"run_event": "push"}):
        expect(drive(forge(**knobs), only="dispatch"), 2, "waited 300s for the dispatch run")


def check_run(app: int) -> dict:
    return {"name": CHECK, "status": "completed", "conclusion": "success", "app": {"id": app}}


def test_required_check_from_another_app_stays_pending() -> None:
    needs = [{"context": CHECK, "integration_id": 15368}]
    api = forge(pulls=[pull()], needs=needs, checks=[check_run(999)])
    expect(drive(api, only="pr"), 2, "waited 3600s")


def test_required_check_from_the_right_app_passes() -> None:
    needs = [{"context": CHECK, "integration_id": 15368}]
    expect(drive(forge(pulls=[pull()], needs=needs, checks=[check_run(15368)]), only="pr"), 0)


def test_classic_protection_requirement_names_its_app_too() -> None:
    protection = {"required_status_checks": {"checks": [{"context": CHECK, "app_id": 15368}]}}
    for app, code in ((999, 2), (15368, 0)):
        api = forge(pulls=[pull()], checks=[check_run(app)])
        api.routes[("GET", f"{R}/rules/branches/main")] = []
        api.routes[("GET", f"{R}/branches/main")] = {
            "commit": {"sha": HEAD},
            "protection": protection,
        }
        assert drive(api, only="pr")[0] == code


def main() -> int:
    tests = {
        n: f
        for n, f in globals().items()
        if n.startswith("test_") and isinstance(f, types.FunctionType)
    }
    failed = 0
    for name, fn in tests.items():
        try:
            fn()
        except Exception as exc:
            failed += 1
            print(f"FAIL {name}: {type(exc).__name__}: {exc}")
        else:
            print(f"ok   {name}")
    print(f"{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
