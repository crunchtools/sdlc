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

import contextlib
import io
import json
import sys
import tempfile
import types
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fake_github import FakeGitHub

from sdlc_jobs._github import APP_LOGIN, Api, ApiError
from sdlc_jobs.life import _hosts, release

REPO = "crunchtools/demo"
R = f"/repos/{REPO}"
DESK = "https://desk.example.org"
DESK_CREDENTIAL = "desk-example-token"
HEAD = "a" * 40  # this clone's HEAD, and origin's
PR_HEAD = "b" * 40  # the release PR's head
MERGE = "c" * 40  # the squash commit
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
    }
    return found | over


class Forge(FakeGitHub):
    """A FakeGitHub that carries the mutable state its callable routes read."""

    st: dict[str, Any]


def forge(**knobs: Any) -> Forge:
    """A forge where HEAD is a fix ahead of v1.2.3. `api.st` is its mutable state.

    tags: {tag: (compare status, commit messages)}; pulls: what the pulls list holds;
    checks: the release PR head's check-runs; spawn: runs a dispatch starts; late: subjects
    on main that the release PR lacks; merge_status: the PUT merge's refusal, if any;
    conclusion: how the dispatch's run ends.
    """
    tags = knobs.get("tags")
    pulls = knobs.get("pulls")
    checks = knobs.get("checks")
    spawn = knobs.get("spawn", 1)
    conclusion = knobs.get("conclusion", "success")
    late = knobs.get("late")
    merge_status = knobs.get("merge_status")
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
                {"id": 100 + i, "html_url": f"https://github.com/{REPO}/actions/runs/{100 + i}"}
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
                "parameters": {"required_status_checks": [{"context": CHECK}]},
            }
        ],
        ("GET", f"{R}/pulls"): lambda _b: st["pulls"],
        ("GET", f"{R}/pulls/7"): lambda _b: st["pulls"][0] if st["pulls"] else pull(),
        ("PUT", f"{R}/pulls/7/merge"): merge,
        ("GET", f"{R}/commits/{PR_HEAD}/check-runs"): lambda _b: {"check_runs": st["checks"]},
        ("GET", f"{R}/commits/{PR_HEAD}/status"): {"statuses": []},
        ("GET", f"{R}/actions/workflows/ci.yml/runs?event=workflow_dispatch*"): lambda _b: {
            "workflow_runs": st["runs"]
        },
        ("GET", f"{R}/actions/workflows/ci.yml/runs?event=push*"): {"workflow_runs": [{"id": 200}]},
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


def fake_desk(post: Any = None, listing: Any = None) -> FakeGitHub:
    """The Desk's REST API: POST /v1/releases answers `post` (or raises it), GET lists leases."""
    return FakeGitHub({("POST", "/v1/releases"): post or {}, ("GET", "/v1/releases"): listing})


def drive(api: FakeGitHub, argv: list[str] | None = None, **knobs: Any) -> tuple[int, str]:
    """Run the release's steps (or the one `only`) against the fakes; (exit code, output).

    knobs: only, origin, branch, head, files, env, desk_url, desk (a fake_desk), digests,
    is_signed, imgs.
    """
    argv = [] if argv is None else argv
    only = knobs.get("only")
    origin = knobs.get("origin", f"https://github.com/{REPO}.git")
    branch = knobs.get("branch", "main")
    head = knobs.get("head", HEAD)
    texts = FILES if knobs.get("files") is None else knobs["files"]
    seen = knobs.get("digests") or {}
    desk_api = knobs.get("desk") or fake_desk(ApiError("POST", "/v1/releases", 0, "no fake desk"))

    def desk(url: str, token: str) -> tuple[Api, str]:
        assert url == knobs.get("desk_url") and token == DESK_CREDENTIAL
        return desk_api, urllib.parse.urlsplit(url).path.rstrip("/")

    def git(*args: str) -> str | None:
        if args == ("remote", "get-url", "origin"):
            return origin + "\n"
        if args == ("rev-parse", "HEAD"):
            return head + "\n"
        if args == ("symbolic-ref", "--quiet", "--short", "HEAD"):
            return branch + "\n"
        if args[0] == "show":
            return texts.get(args[1].removeprefix("HEAD:"))
        return None

    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    fakes = {
        "connect": lambda _run: api,
        "git": git,
        "desk": desk,
        "digest_of": lambda ref: seen.get(ref, DIGEST),
        "signed": lambda _ref: knobs.get("is_signed", True),
        "ENV": knobs.get("env") or {},
        "TIMER": (lambda: now[0], sleep),
        "today": lambda: "2026-12-04",
        "images": lambda _root, _repo: knobs.get("imgs") or [],
    }
    saved = {name: getattr(release, name) for name in fakes}
    saved_load = release._hosts.load
    release._KNOWN.clear()
    out = io.StringIO()
    try:
        for name, value in fakes.items():
            setattr(release, name, value)
        release._hosts.load = lambda: _hosts.Hosts(desk_url=knobs.get("desk_url"))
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
    text = expect(drive(forge(pulls=[pull()], checks=checks), only="pr"), 1, f"{CHECK} (failure)")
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
    expect(drive(api, only="merged"), 1, f"{CHECK} (failure)")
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
    pushes = {"workflow_runs": [{"id": 200}, {"id": 201}]}
    api.routes[("GET", f"{R}/actions/workflows/ci.yml/runs?event=push*")] = pushes
    expect(image(api), 2, "2 runs could be the landing run")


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
        "identify\tgithub",
        "preflight\tgithub",
        "lease\tgithub,desk",
        "dispatch\tgithub",
        "pr\tgithub",
        "merged\tgithub",
        "image\tgithub",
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
