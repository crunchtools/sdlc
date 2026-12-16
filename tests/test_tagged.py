#!/usr/bin/env python3
"""`sdlc_jobs/_tagged.py` must publish a tag only when the tag is the App's or a maintainer's.

A `promote_tag` dispatch builds an existing tag's commit and promotes it, so the module
decides which commit that is, whether the tree carries the version, and who made the tag.
A fake `Tools` serves the few GitHub API paths it reads; nothing here reaches the network.

Run: tests/test_tagged.py   (needs python3 only)
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sdlc_jobs import _tagged
from sdlc_jobs._core import CannotRunError, Response, Tools

REPO = "crunchtools/demo"
APP = "ashigaru-crunchtools-com[bot]"
COMMIT = "7" * 40
TAG_OBJECT = "8" * 40
MOVED = "9" * 40
DISPATCH = "d" * 40
EVENT = {"repository": {"default_branch": "main"}, "inputs": {"promote_tag": "v1.2.3"}}
ENV = {"GITHUB_REPOSITORY": REPO, "GITHUB_REF": "refs/heads/main", "GITHUB_SHA": DISPATCH}


def answer(doc: object, status: int = 200) -> Response:
    return Response(status, json.dumps(doc).encode())


class FakeTools(Tools):
    """Serves the tag, its activity, its Release and its pusher's role from tables."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.ref: dict | None = {"object": {"type": "commit", "sha": COMMIT}}
        self.annotated: dict | None = {"object": {"type": "commit", "sha": COMMIT}}
        self.activity: list[dict] = [{"after": COMMIT, "actor": {"login": APP}}]
        self.activity_status = 200
        self.release: dict | None = None  # None: the tag has no Release
        self.role_status = 0  # nonzero: the permission lookup answers it
        self.roles: dict[str, str] = {}  # login -> role_name; others are 404
        self.pages: dict[int, object] = {}  # page of the tag list -> its body; others are empty

    def http(
        self, method: str, url: str, _headers: object, payload: bytes | None = None
    ) -> Response:
        del payload
        path = url.removeprefix("https://api.github.com")
        self.calls.append(path)
        assert method == "GET", method

        ref = f"/repos/{REPO}/git/ref/tags/v1.2.3"
        if path in (ref, f"/repos/{REPO}/releases/tags/v1.2.3"):
            found = self.ref if path == ref else self.release
            return answer(found) if found is not None else Response(404, b"")
        if path == f"/repos/{REPO}/git/tags/{TAG_OBJECT}":
            return answer(self.annotated)
        if path.startswith(f"/repos/{REPO}/activity?"):
            assert "ref=refs%2Ftags%2Fv1.2.3" in path, path
            return answer(self.activity, self.activity_status)
        if "/collaborators/" in path:
            login = path.split("/collaborators/")[1].removesuffix("/permission")
            if self.role_status:
                return Response(self.role_status, b"boom")
            role = self.roles.get(login)
            return answer({"role_name": role}) if role else Response(404, b"")
        assert path.startswith(f"/repos/{REPO}/tags?"), path
        return answer(self.pages.get(int(path.rpartition("page=")[2]), []))


def refusal(fn: Callable[[], Any]) -> str:
    """The message of the CannotRunError `fn` raises, or a failed assertion."""
    try:
        fn()
    except CannotRunError as exc:
        return str(exc)
    raise AssertionError("expected a refusal (exit 2)")


def quietly(fn: Callable[[], Any]) -> Any:
    with contextlib.redirect_stdout(io.StringIO()):
        return fn()


def untrusted(t: FakeTools) -> str | None:
    return _tagged.untrusted(t, ENV, REPO, "v1.2.3")


def test_requested_is_only_a_dispatch_naming_a_tag() -> None:
    assert _tagged.requested("workflow_dispatch", EVENT) == "v1.2.3"
    assert _tagged.requested("push", EVENT) is None
    assert _tagged.requested("workflow_dispatch", {}) is None
    assert _tagged.requested("workflow_dispatch", {"inputs": {"promote_tag": "  "}}) is None
    assert (
        _tagged.requested("workflow_dispatch", {"inputs": {"promote_tag": " v1.0.0 "}}) == "v1.0.0"
    )


def test_version_of_takes_only_vxyz() -> None:
    assert _tagged.version_of("v1.2.3") == "1.2.3"
    assert _tagged.version_of("v0.10.0") == "0.10.0"
    for bad in ("1.2.3", "v1.2", "v1.2.3-rc1", "v01.2.3", "v1.2.3 ", "main"):
        assert "not vX.Y.Z" in refusal(lambda tag=bad: _tagged.version_of(tag)), bad


def test_tag_commit_of_a_lightweight_tag() -> None:
    t = FakeTools()
    assert _tagged.tag_commit(t, ENV, REPO, "v1.2.3") == COMMIT


def test_tag_commit_goes_through_an_annotated_tag() -> None:
    t = FakeTools()
    t.ref = {"object": {"type": "tag", "sha": TAG_OBJECT}}
    assert _tagged.tag_commit(t, ENV, REPO, "v1.2.3") == COMMIT
    assert f"/repos/{REPO}/git/tags/{TAG_OBJECT}" in t.calls


def test_tag_commit_refuses_a_missing_tag_or_one_that_names_no_commit() -> None:
    t = FakeTools()
    t.ref = None
    assert "has no tag v1.2.3" in refusal(lambda: _tagged.tag_commit(t, ENV, REPO, "v1.2.3"))
    t.ref = {"object": {"type": "tree", "sha": COMMIT}}
    assert "does not name a commit" in refusal(lambda: _tagged.tag_commit(t, ENV, REPO, "v1.2.3"))
    t.ref = {"object": {"type": "commit", "sha": "abc"}}
    assert "does not name a commit" in refusal(lambda: _tagged.tag_commit(t, ENV, REPO, "v1.2.3"))
    t.ref = {"object": {"type": "tag", "sha": TAG_OBJECT}}
    t.annotated = {"object": {"type": "tag", "sha": MOVED}}  # a tag of a tag
    assert "does not name a commit" in refusal(lambda: _tagged.tag_commit(t, ENV, REPO, "v1.2.3"))


def pin(t: FakeTools, env: dict[str, str] | None = None, *, planned: bool = False) -> Any:
    return quietly(
        lambda: _tagged.pinned("workflow_dispatch", EVENT, env or ENV, t, planned=planned)
    )


def test_pinned_without_a_promote_tag_leaves_the_environment_alone() -> None:
    t = FakeTools()
    assert _tagged.pinned("push", EVENT, ENV, t, planned=True) is ENV
    assert _tagged.pinned("workflow_dispatch", {}, ENV, t, planned=False) is ENV
    assert not t.calls


def test_pinned_sets_the_tags_commit_and_keeps_the_dispatch_head() -> None:
    env = pin(FakeTools())
    assert env["GITHUB_SHA"] == COMMIT and env["SDLC_DISPATCH_SHA"] == DISPATCH
    assert env["GITHUB_REPOSITORY"] == REPO


def test_pinned_refuses_a_version_beside_the_tag_and_a_side_branch() -> None:
    event = {**EVENT, "inputs": {"promote_tag": "v1.2.3", "version": "1.2.3"}}
    msg = refusal(
        lambda: _tagged.pinned("workflow_dispatch", event, ENV, FakeTools(), planned=False)
    )
    assert "two dispatches" in msg, msg
    topic = {**ENV, "GITHUB_REF": "refs/heads/topic"}
    assert "default branch's workflow" in refusal(lambda: pin(FakeTools(), topic))
    nodefault = {"inputs": EVENT["inputs"]}
    msg = refusal(
        lambda: _tagged.pinned("workflow_dispatch", nodefault, ENV, FakeTools(), planned=False)
    )
    assert "default branch's workflow" in msg, msg


def test_pinned_refuses_a_malformed_tag_before_asking_the_api() -> None:
    t = FakeTools()
    event = {**EVENT, "inputs": {"promote_tag": "1.2.3"}}
    assert "not vX.Y.Z" in refusal(
        lambda: _tagged.pinned("workflow_dispatch", event, ENV, t, planned=False)
    )
    assert not t.calls


def plan_env(**plan: Any) -> dict[str, str]:
    return {**ENV, "SDLC_CHECK": json.dumps(plan)}


def test_pinned_planned_accepts_the_plan_that_agrees() -> None:
    env = plan_env(promote_tag={"version": "1.2.3", "sha": COMMIT})
    assert pin(FakeTools(), env, planned=True)["GITHUB_SHA"] == COMMIT


def test_pinned_planned_refuses_a_tag_that_moved_since_check() -> None:
    env = plan_env(promote_tag={"version": "1.2.3", "sha": MOVED})
    msg = refusal(lambda: pin(FakeTools(), env, planned=True))
    assert COMMIT in msg and "refused" in msg, msg


def test_pinned_planned_refuses_a_plan_that_names_another_tag_or_none() -> None:
    for env in (
        plan_env(promote_tag={"version": "1.2.4", "sha": COMMIT}),
        plan_env(promote_tag="v1.2.3"),
        plan_env(image=True),
        dict(ENV),  # no SDLC_CHECK at all
    ):
        msg = refusal(lambda e=env: pin(FakeTools(), e, planned=True))
        assert "does not name promote_tag v1.2.3" in msg, msg
    assert pin(FakeTools(), dict(ENV), planned=False)["GITHUB_SHA"] == COMMIT  # check needs none


TREE = {
    "CHANGELOG.md": "# Changelog\n\n## [Unreleased]\n\n## [1.2.3] - 2026-11-26\n\n- x\n",
    "pyproject.toml": '[project]\nname = "demo"\nversion = "1.2.3"\n',
}


def reader(files: dict[str, str]) -> Callable[[str], str | None]:
    return files.get


def test_tree_refusals_none_for_a_tree_that_carries_the_version() -> None:
    assert _tagged.tree_refusals(reader(TREE), "1.2.3") == []


def test_tree_refusals_changelog_newest_heading_must_be_the_version() -> None:
    old = {**TREE, "CHANGELOG.md": "## [Unreleased]\n\n## [1.2.2] - 2026-11-01\n"}
    assert _tagged.tree_refusals(reader(old), "1.2.3") == [
        "CHANGELOG.md's newest release is '1.2.2', not 1.2.3"
    ]
    for files in (
        {**TREE, "CHANGELOG.md": "## [Unreleased]\n"},
        {"pyproject.toml": TREE["pyproject.toml"]},
    ):
        found = _tagged.tree_refusals(reader(files), "1.2.3")
        assert found and "is None, not 1.2.3" in found[0], found


def test_tree_refusals_stated_version_must_be_the_version() -> None:
    other = {**TREE, "pyproject.toml": '[project]\nname = "demo"\nversion = "1.2.4"\n'}
    assert _tagged.tree_refusals(reader(other), "1.2.3") == [
        "pyproject.toml states '1.2.4', not 1.2.3"
    ]
    both = {**other, "CHANGELOG.md": "## [1.2.2]\n"}
    assert len(_tagged.tree_refusals(reader(both), "1.2.3")) > 1


def test_tree_refusals_package_json_states_the_version() -> None:
    node = {"CHANGELOG.md": TREE["CHANGELOG.md"], "package.json": '{"version": "1.2.3"}'}
    assert _tagged.tree_refusals(reader(node), "1.2.3") == []
    node["package.json"] = '{"version": "2.0.0"}'
    assert _tagged.tree_refusals(reader(node), "1.2.3") == [
        "package.json states '2.0.0', not 1.2.3"
    ]
    node["package.json"] = "{not json"
    found = _tagged.tree_refusals(reader(node), "1.2.3")
    assert len(found) == 1 and "package.json does not parse" in found[0], found


def test_tree_refusals_a_tree_that_states_no_version_is_left_to_promote() -> None:
    assert _tagged.tree_refusals(reader({"CHANGELOG.md": TREE["CHANGELOG.md"]}), "1.2.3") == []
    bare = {"CHANGELOG.md": TREE["CHANGELOG.md"], "pyproject.toml": "[tool.sdlc]\n"}
    assert _tagged.tree_refusals(reader(bare), "1.2.3") == []


def test_untrusted_the_app_as_pusher_is_trusted() -> None:
    t = FakeTools()
    assert untrusted(t) is None
    assert not [c for c in t.calls if "/collaborators/" in c]


def test_untrusted_picks_the_newest_push_that_set_what_the_tag_names_now() -> None:
    t = FakeTools()
    t.activity = [
        {"after": "0" * 40, "actor": {"login": "mallory"}},  # a later deletion
        {"after": COMMIT, "actor": {"login": APP}},
        {"after": COMMIT, "actor": {"login": "mallory"}},  # an older push of the same object
    ]
    assert untrusted(t) is None


def test_untrusted_an_admin_release_is_trusted_with_only_a_deletion_in_the_log() -> None:
    t = FakeTools()
    t.activity = [{"after": "0" * 40, "actor": {"login": "scott"}}]
    t.release = {"author": {"login": "scott"}}
    t.roles = {"scott": "admin"}
    assert untrusted(t) is None


def test_untrusted_a_maintainer_pusher_is_trusted() -> None:
    t = FakeTools()
    t.activity = [{"after": COMMIT, "actor": {"login": "maint"}}]
    t.roles = {"maint": "maintain"}
    assert untrusted(t) is None


def test_untrusted_a_writer_is_refused() -> None:
    t = FakeTools()
    t.activity = [{"after": COMMIT, "actor": {"login": "dev"}}]
    t.roles = {"dev": "write"}
    why = untrusted(t)
    assert why and "the push that set it was made by dev" in why, why
    t.roles = {}  # not a collaborator at all
    assert untrusted(t)


def test_untrusted_a_bot_that_is_not_the_app_is_refused_without_a_lookup() -> None:
    t = FakeTools()
    t.activity = [{"after": COMMIT, "actor": {"login": "dependabot[bot]"}}]
    t.roles = {"dependabot[bot]": "admin"}
    why = untrusted(t)
    assert why and "dependabot[bot]" in why, why
    assert not [c for c in t.calls if "/collaborators/" in c]


def test_untrusted_a_trusted_release_does_not_vouch_for_an_untrusted_pusher() -> None:
    t = FakeTools()
    t.activity = [{"after": COMMIT, "actor": {"login": "dev"}}]
    t.release = {"author": {"login": "scott"}}
    t.roles = {"dev": "write", "scott": "admin"}
    why = untrusted(t)
    assert why and "was made by dev" in why, why
    t.activity = [{"after": COMMIT, "actor": {"login": APP}}]
    t.release = {"author": {"login": "dev"}}  # and the other way round
    why = untrusted(t)
    assert why and "its Release was made by dev" in why, why


def test_untrusted_no_record_of_a_maker_is_refused() -> None:
    t = FakeTools()
    t.activity = []
    why = untrusted(t)
    assert why and "nothing records who made v1.2.3" in why, why
    t.activity = [{"after": MOVED, "actor": {"login": APP}}]  # a push of some other object
    assert untrusted(t)
    t.activity = [{"after": COMMIT, "actor": None}]  # a push with no actor: no one named
    why = untrusted(t)
    assert why and "no one named" in why, why


def test_untrusted_an_api_error_cannot_run() -> None:
    t = FakeTools()
    t.activity_status = 500
    msg = refusal(lambda: untrusted(t))
    assert "answered 500" in msg, msg
    t = FakeTools()
    t.activity = [{"after": COMMIT, "actor": {"login": "dev"}}]
    t.roles = {}
    t.role_status = 500
    assert "answered 500" in refusal(lambda: untrusted(t))


def test_refused_prints_one_error_per_reason() -> None:
    t = FakeTools()
    t.activity = []
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "CHANGELOG.md").write_text("## [1.2.2]\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            assert _tagged.refused(t, ENV, root, "v1.2.3") is True
        lines = out.getvalue().splitlines()
        assert (
            len(lines) > 1
            and not lines[2:]
            and all(x.startswith("::error::promote_tag v1.2.3 refused:") for x in lines)
        )
        (root / "CHANGELOG.md").write_text(TREE["CHANGELOG.md"])
        t.activity = [{"after": COMMIT, "actor": {"login": APP}}]
        assert quietly(lambda: _tagged.refused(t, ENV, root, "v1.2.3")) is False


def names(*tags: str) -> list[dict]:
    return [{"name": n} for n in tags]


def newest(t: FakeTools, version: str = "1.2.3") -> bool:
    return quietly(lambda: _tagged.newest(t, ENV, REPO, version))


def test_newest_a_newer_tag_keeps_latest_off() -> None:
    t = FakeTools()
    t.pages = {1: names("v1.2.3", "v1.3.0", "v1.0.0")}
    assert newest(t) is False
    t.pages = {1: names("v2.0.0")}
    assert newest(t) is False
    t.pages = {1: names("v1.2.10")}  # compared as numbers, not text
    assert newest(t) is False


def test_newest_older_equal_or_non_semver_tags_leave_it_the_newest() -> None:
    t = FakeTools()
    t.pages = {1: names("v1.2.3", "v1.2.2", "v0.9.9", "v9.9.9-rc1", "9.9.9", "latest", "v1.2")}
    assert newest(t) is True
    t.pages = {}
    assert newest(t) is True


def test_newest_reads_every_page_of_a_full_listing() -> None:
    t = FakeTools()
    older = names(*(f"v0.0.{i}" for i in range(100)))
    t.pages = {1: older, 2: older, 3: names("v5.0.0")}
    assert newest(t) is False
    assert [c.rpartition("page=")[2] for c in t.calls] == ["1", "2", "3"]
    t = FakeTools()
    t.pages = {1: older, 2: names("v0.1.0")}
    assert newest(t) is True
    assert len(t.calls) == len(t.pages)  # a short page is the last one


def test_newest_a_listing_that_is_not_a_list_cannot_run() -> None:
    t = FakeTools()
    t.pages = {1: {"message": "nope"}}
    assert "cannot be listed" in refusal(lambda: newest(t))


HEAD = "a" * 40  # the default branch's head, past the release


def listed(*pairs: tuple[str, str]) -> list[dict]:
    return [{"name": n, "commit": {"sha": c}} for n, c in pairs]


def scheduled(t: FakeTools) -> dict | None:
    return quietly(lambda: _tagged.scheduled(t, {**ENV, "GITHUB_SHA": HEAD}))


def test_scheduled_names_the_newest_release_when_the_head_is_past_it() -> None:
    t = FakeTools()
    t.pages = {1: listed(("v1.10.0", COMMIT), ("v1.9.9", MOVED), ("v2.0.0-rc1", HEAD))}
    assert scheduled(t) == {"version": "1.10.0", "sha": COMMIT}


def test_scheduled_is_none_on_a_tagged_head_or_with_no_release() -> None:
    t = FakeTools()
    t.pages = {1: listed(("v1.2.3", COMMIT), ("v1.0.0", HEAD))}
    assert scheduled(t) is None, "an older release on the head is still a release here"
    t.pages = {1: listed(("nightly", HEAD), ("v1.2", COMMIT))}
    assert scheduled(t) is None


def test_scheduled_reads_every_page() -> None:
    t = FakeTools()
    t.pages = {1: listed(*[("v0.0.1", MOVED)] * _tagged.PER_PAGE), 2: listed(("v0.1.0", COMMIT))}
    assert scheduled(t) == {"version": "0.1.0", "sha": COMMIT}


def test_scheduled_an_unreadable_listing_or_commit_cannot_run() -> None:
    t = FakeTools()
    t.pages = {1: {"message": "nope"}}
    assert "cannot be listed" in refusal(lambda: scheduled(t))
    t.pages = {1: [{"name": "v1.2.3", "commit": {}}]}
    assert "does not name a commit" in refusal(lambda: scheduled(t))


def rebuilt(t: FakeTools, said: object, event_name: str = "schedule") -> Any:
    env = {**ENV, "GITHUB_SHA": HEAD}
    return quietly(lambda: _tagged.rebuilt(event_name, env, t, said))


def test_rebuilt_pins_a_schedule_to_the_tags_commit() -> None:
    env = rebuilt(FakeTools(), {"version": "1.2.3", "sha": COMMIT})
    assert env["GITHUB_SHA"] == COMMIT and env["SDLC_SCHEDULED_SHA"] == HEAD


def test_rebuilt_leaves_a_tagged_head_and_every_other_event_alone() -> None:
    t = FakeTools()
    assert rebuilt(t, None)["GITHUB_SHA"] == HEAD
    for event_name in ("push", "workflow_dispatch", "pull_request"):
        assert rebuilt(t, {"version": "1.2.3", "sha": COMMIT}, event_name)["GITHUB_SHA"] == HEAD
    assert not t.calls, "nothing to resolve"


def test_rebuilt_refuses_a_moved_tag_or_a_malformed_plan() -> None:
    t = FakeTools()
    assert "check planned: refused" in refusal(
        lambda: rebuilt(t, {"version": "1.2.3", "sha": MOVED})
    )
    for bad in ({"version": "1.2"}, {"sha": COMMIT}, "1.2.3", {"version": "01.2.3"}):
        assert "not a release version" in refusal(lambda said=bad: rebuilt(t, said)), bad


def main() -> int:
    tests = {n: f for n, f in globals().items() if n.startswith("test_") and callable(f)}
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
