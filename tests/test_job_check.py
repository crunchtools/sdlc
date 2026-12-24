#!/usr/bin/env python3
"""`sdlc_jobs/check.py` must plan honestly and still gate (marketplace-free-ci.md).

The job writes the plan every later job reads, so a wrong `image`, `release` or
`write` either skips a release or runs one nobody merged. A fake `Tools` records each
argv and API call and answers from a script; nothing here runs podman, skopeo or the
GitHub API.

Run: tests/test_job_check.py   (needs python3 only)
"""

from __future__ import annotations

import base64
import contextlib
import gzip
import io
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from http import HTTPStatus
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sdlc_jobs import _bootstrap, _bump, _core, _parent, _tools, check
from sdlc_jobs._core import CannotRunError, Response, Tools
from sdlc_jobs._github import APP_LOGIN
from sdlc_jobs._prs import blob_sha, tested_line


def no_container_id(mountinfo: str = "") -> str:
    """The fake engine answers to HOSTNAME; a suite that itself runs in a
    container must not find its own id in mountinfo first."""
    del mountinfo
    return ""


_core.own_container_id = no_container_id

REPO = "crunchtools/demo"
SHA = "0123456789abcdef0123456789abcdef01234567"
BASE_SHA = "b" * 40
DEFAULT_TIP = "d" * 40
RELEASE_DAY = "2026-12-04"  # the day the fake's commits were made
DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64
# skopeo refuses a reference with both a tag and a digest; the fake refuses it the same
TAG_AND_DIGEST = re.compile(r"/[^/@]+:[^/@]+@")
SKOPEO_REFUSES = "Docker references with both a tag and digest are currently not supported"
EVENT = {"repository": {"default_branch": "main"}}


def cp(rc: int = 0, out: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], rc, out, "")


SDLC_REF = "quay.io/crunchtools/sdlc@sha256:" + "c" * 64


def ran_launcher(argv: list[str]) -> bool:
    """The pinned launcher `check` printed and then ran: <tmp>/sdlc-launcher-*/sdlc."""
    return Path(argv[0]).name == "sdlc" and Path(argv[0]).parent.name.startswith("sdlc-launcher-")


def gated(t: FakeTools, command: str = "ci") -> bool:
    return any(c == command for c, _ in t.launched)


class FakeTools(Tools):
    published: tuple[int, str] | None = None  # the poll's label read's rc and answer, as is

    def __init__(self, gate_rc: int = 0, prs: list | None = None) -> None:
        self.argvs: list[list[str]] = []
        self.launched: list[tuple[str, dict]] = []
        self.calls: list[tuple[str, str, bytes | None]] = []
        self.gate_rc = gate_rc
        self.review_rc = 0  # what the launcher's `gourmand` exits with
        self.kept: dict[str, str] = {}  # command -> the failed summary its run keeps
        self.prs = prs if prs is not None else []
        self.audit_rc = 0
        self.audit_out: str | None = None  # None: the report for audit_rc
        self.base: str | None = DIGEST_A  # None: skopeo cannot read the parent
        self.built_on: str | None = DIGEST_A  # None: the published image has no label
        self.image = SDLC_REF  # what this container says it was run from
        self.stdin: list[str | None] = []
        self.cwds: list[str | None] = []
        self.envs: list[dict[str, str]] = []  # each run's env, in argvs' order
        self.env: dict[str, str] = {}  # added to the job's environment
        self.trees: dict[str, str] = {}  # commit -> tree, for gated_on_pr
        self.parents: dict[str, list[str]] = {}  # commit -> its parents, for release_of
        self.listings: dict[str, list[dict]] = {}  # tree -> its recursive listing
        self.blobs: dict[str, str] = {}  # blob -> its text
        self.blob_answers: dict[str, dict] = {}  # blob -> what the API answers instead
        self.truncated: set[str] = set()  # trees whose listing GitHub truncates
        self.head_ref = ""  # a pull request's head branch, in the event
        self.head_sha = ""  # a pull request's head commit, in the event
        self.jobs: list[dict] = []  # the jobs of the merged PR head's ci.yml run
        self.runs: list[dict] = [{"id": 9}]  # the merged PR head's ci.yml runs, `jobs` run 9's
        self.run_jobs: dict[int, list[dict]] = {}  # another run's jobs
        self.logs: dict[int, str | int] = {}  # job id -> its log, or the status it answers
        self.checkout_tree = "7" * 40  # `git rev-parse HEAD^{tree}` in the workspace
        self.runs_status = 200  # what listing the merged PR head's Actions runs answers
        self.pulls_status = 200  # what listing the pushed commit's pull requests answers
        self.pulls_said = b'{"message": "Resource not accessible by integration"}'
        self.pr_base = BASE_SHA  # the pull request's base.sha, in the event
        self.before: str | None = None  # a push's `before`, in the event
        self.inputs: dict[str, Any] | None = None  # a dispatch's inputs, in the event
        self.branches = {"chore/release-1.2.3": 200}  # a ref lookup's status; others are 404
        self.branch_fragments: list[str] | None = None  # changelog.d on it; None: there is none
        self.head_repo = ""  # a pull request's head repo, in the event
        self.private = False  # the event's repository.private
        self.tags = f"{SHA}\trefs/tags/v1.2.3\n"  # `git ls-remote --tags origin`: a release here
        self.tag_files: dict[str, str] = {}  # the tree a rebuild fetches beside the head's
        self.tag_maker = APP_LOGIN  # who pushed each tag, as the activity log records it
        self.base_log: str | None = None  # CHANGELOG.md at the diff base; None: it has none
        self.tag_log: str | None = None  # CHANGELOG.md at the newest tag; None: base_log's
        self.pr_files: list[dict] | None = [{"filename": "src/x.py"}]  # None: the API refuses
        self.sarif: dict[str, str] = {}  # what `sdlc sarif` writes, file name -> text
        self.sarif_rc = 0
        self.planned: list[str] | None = None  # the planner's list; None: what `sarif` names
        self.upload_status = 202
        self.upload_body = b'{"message": "refused"}'

    def run(
        self,
        argv: list[str],
        *,
        input: str | None = None,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        stream: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del stream  # captured or streamed, the fake answers the same
        self.argvs.append(argv)
        self.stdin.append(input)
        self.cwds.append(cwd)
        self.envs.append(dict(env or {}))
        if argv[0] == "podman" and argv[-2:] == ["inspect", "job-ctr"]:
            mount = {"Destination": tempfile.gettempdir(), "Source": "/host/tmp"}
            return cp(
                0, json.dumps([{"Mounts": [mount], "ImageName": self.image, "Image": "c0ffee"}])
            )
        if argv == [check.SDLC, "launcher", self.image]:
            return cp(0, "#!/bin/sh\n")
        if ran_launcher(argv):
            return self.launcher(argv, env)
        return self.tool(argv)

    def launcher(
        self, argv: list[str], env: Mapping[str, str] | None
    ) -> subprocess.CompletedProcess[str]:
        """The launcher's targets: the gates, Gourmand, the SARIF scan, the audit."""
        self.launched.append((argv[1], dict(env or {})))
        if argv[1] in self.kept:
            state = Path(self.cwds[-1] or ".") / ".git" / "sdlc"
            state.mkdir(parents=True, exist_ok=True)
            (state / f"last-{argv[1]}.failed").write_text(self.kept[argv[1]])
        if argv[1] == "ci":
            return cp(self.gate_rc)
        if argv[1] == check.REVIEW:
            assert argv[2:] == [], argv
            return cp(self.review_rc)
        if argv[1] == "sarif":
            # The launcher mounts the host path; this container sees it under its temp.
            host = (env or {})["SDLC_HOST_SARIF"]
            out = Path(tempfile.gettempdir()) / Path(host).relative_to("/host/tmp")
            for name, text in self.sarif.items():
                (out / name).write_text(text)
            files = {f: c for c, (_, f) in check.SARIF_FILES.items()}
            planned = self.planned
            if planned is None:
                planned = [files[name] for name in self.sarif]
            if planned != ["-"]:  # "-": the planner wrote no list
                (out / check.SARIF_PLANNED).write_text("".join(f"{c}\n" for c in planned))
            return cp(self.sarif_rc)
        assert argv[2:] == ["--", "--report"], argv
        return cp(self.audit_rc, self.report() if self.audit_out is None else self.audit_out)

    def tool(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        """The image's other tools: git, and skopeo reading the parent."""
        if argv[0] == "git":
            return self.git(argv)
        if argv[:2] == ["skopeo", "inspect"]:
            if TAG_AND_DIGEST.search(argv[-1]):
                return cp(1, SKOPEO_REFUSES)  # as skopeo does (a2649)
            if "--format" in argv:
                return cp(0, self.base) if self.base else cp(1)
            if self.published is not None:
                return cp(*self.published)
            labels = {_parent.BASE_LABEL: self.built_on} if self.built_on else {}
            return cp(0, json.dumps({"Labels": labels}))
        raise AssertionError(f"unexpected argv {argv}")

    def git(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        """Tags, the fetched commit, and the base's CHANGELOG; any other git succeeds."""
        if argv[:2] == ["git", "ls-remote"]:
            return cp(0, self.tags)
        if argv[:2] == ["git", "checkout"] and "sdlc-rebuild-" in (self.cwds[-1] or ""):
            for name, text in self.tag_files.items():
                (Path(self.cwds[-1] or ".") / name).write_text(text)
        if argv[:2] == ["git", "rev-parse"]:
            parsed = {"FETCH_HEAD": DEFAULT_TIP, "HEAD^{tree}": self.checkout_tree}
            return cp(0, parsed.get(argv[2], "") + "\n")
        if argv[:2] == ["git", "ls-tree"]:
            return cp(0, "" if self.base_log is None else "CHANGELOG.md\n")
        if argv[:2] == ["git", "show"]:
            if self.tag_log is not None and argv[2].startswith(DEFAULT_TIP):
                return cp(0, self.tag_log)  # the tag, which FETCH_HEAD names
            return cp(0, self.base_log or "")
        return cp(0)

    def tag_list(self) -> list[dict]:
        """`tags` as GET /repos/.../tags lists them: an annotated tag by its commit."""
        named: dict[str, str] = {}
        for line in self.tags.splitlines():
            commit, _, ref = line.partition("\t")
            name = ref.removeprefix("refs/tags/")
            if name.endswith("^{}") or name not in named:
                named[name.removesuffix("^{}")] = commit
        return [{"name": n, "commit": {"sha": c}} for n, c in named.items()]

    def report(self) -> str:
        """What `sdlc pip-audit -- --report` prints: its log, then the report line."""
        vulns = [{"id": "CVE-1", "fix_versions": ["2.0"]}] if self.audit_rc == 1 else []
        deps = [{"name": "foo", "version": "1.0", "vulns": vulns}]
        doc = json.dumps({"dependencies": deps})
        return f"{check.AUDIT_REPORT}forged by the repo\nFound 1\n{check.AUDIT_REPORT}{doc}\n"

    def http(
        self, method: str, url: str, _headers: object, payload: bytes | None = None
    ) -> Response:
        path = url.removeprefix("https://api.github.com")
        self.calls.append((method, path, payload))
        if method == "GET" and "/pulls/1/files?" in path:
            listed = None if self.pr_files is None else json.dumps(self.pr_files).encode()
            return Response(403, b"") if listed is None else Response(200, listed)
        if method == "GET" and path.endswith("/pulls"):
            ok = self.pulls_status == HTTPStatus.OK
            return Response(
                self.pulls_status, json.dumps(self.prs).encode() if ok else self.pulls_said
            )
        if method == "GET" and "/git/commits/" in path:
            sha = path.rpartition("/")[2]
            doc = {
                "tree": {"sha": self.trees[sha]},
                "parents": [{"sha": p} for p in self.parents.get(sha, [])],
                "committer": {"date": f"{RELEASE_DAY}T12:00:00Z"},
            }
            return Response(200, json.dumps(doc).encode())
        if method == "GET" and "/actions/runs?" in path:
            runs = [
                {"path": ".github/workflows/ci.yml", "head_repository": {"full_name": REPO}, **r}
                for r in self.runs
            ]
            listed = {"workflow_runs": runs} if self.runs_status == HTTPStatus.OK else {}
            return Response(self.runs_status, json.dumps(listed).encode())
        if method == "GET" and path.endswith("/jobs") and "/actions/runs/" in path:
            run = int(path.split("/")[-2])
            jobs = self.jobs if run == 9 else self.run_jobs.get(run, [])
            return Response(200, json.dumps({"jobs": jobs}).encode())
        return self.rest(method, path)

    def fragments_on_branch(self, method: str, path: str) -> Response | None:
        """changelog.d on the release branch, from `branch_fragments`; None for another call."""
        if method != "GET" or "/contents/changelog.d?ref=" not in path:
            return None
        if self.branch_fragments is None:
            return Response(404, b"")
        listed = [{"path": f, "type": "file"} for f in self.branch_fragments]
        return Response(200, json.dumps(listed).encode())

    def rest(self, method: str, path: str) -> Response:
        """A ref lookup answers `branches`; the SARIF upload `upload_status`; the rest succeed.

        A tree is listed from `listings` and a blob read from `blobs`.
        """
        if method == "GET" and "/actions/jobs/" in path and path.endswith("/logs"):
            log = self.logs.get(int(path.split("/")[-2]), 410)  # absent: GitHub let it expire
            return Response(log, b"") if isinstance(log, int) else Response(200, log.encode())
        if method == "GET" and "/git/trees/" in path:
            tree = path.partition("/git/trees/")[2].removesuffix("?recursive=1")
            doc = {"tree": self.listings[tree], "truncated": tree in self.truncated}
            return Response(200, json.dumps(doc).encode())
        if method == "GET" and "/git/blobs/" in path:
            blob = path.rpartition("/")[2]
            text = self.blobs[blob]
            body = {"content": base64.b64encode(text.encode()).decode(), "encoding": "base64"}
            return Response(200, json.dumps(self.blob_answers.get(blob, body)).encode())
        if method == "GET" and f"/repos/{REPO}/tags?" in path:
            return Response(200, json.dumps(self.tag_list() if "page=1" in path else []).encode())
        return self.tag_records(method, path) or self.branch_ref(method, path)

    def tag_records(self, method: str, path: str) -> Response | None:
        """A tag's ref, its pusher in the activity log (`tag_maker`) and a writer's role."""
        named = {t["name"]: t["commit"]["sha"] for t in self.tag_list()}
        if method == "GET" and "/git/ref/tags/" in path:
            sha = named.get(path.rpartition("/")[2])
            doc = {"object": {"type": "commit", "sha": sha}}
            return Response(200, json.dumps(doc).encode()) if sha else Response(404, b"")
        if method == "GET" and "/activity?ref=refs%2Ftags%2F" in path:
            sha = named.get(path.partition("%2Ftags%2F")[2].partition("&")[0])
            doc = [{"after": sha, "actor": {"login": self.tag_maker}}]
            return Response(200, json.dumps(doc).encode())
        if method == "GET" and "/releases/tags/" in path:
            return Response(404, b"")
        if method == "GET" and path.endswith("/permission"):
            return Response(200, b'{"role_name": "write"}')
        return None

    def branch_ref(self, method: str, path: str) -> Response:
        """The rest of `rest`: a branch's ref, the SARIF upload and the other writes."""
        if method == "GET" and "/git/ref/heads/" in path:
            status = self.branches.get(path.partition("/git/ref/heads/")[2], 404)
            return Response(status, b'{"object": {"sha": "c"}}' if status == 200 else b"")
        if method == "POST" and path.endswith("/code-scanning/sarifs"):
            return Response(self.upload_status, self.upload_body)
        return self.fragments_on_branch(method, path) or Response(
            204 if method == "PUT" else 201, b""
        )


def pr(ref: str = "ashigaru/release-1.2.3", user: str = "ashigaru[bot]", repo: str = REPO) -> dict:
    return {
        "number": 7,
        "merged_at": "2026-11-23T00:00:00Z",
        "head": {"ref": ref, "repo": {"full_name": repo}},
        "base": {"ref": "main"},
        "user": {"login": user},
    }


def logged(*lines: str) -> str:
    """A job log: each line after its timestamp, as GitHub serves it."""
    return "".join(f"2026-12-04T14:41:51.1234567Z {line}\n" for line in lines)


def go(
    event_name: str,
    tools: FakeTools,
    *,
    files: dict[str, str] | None = None,
    cron: str | None = None,
    ref: str = "refs/heads/main",
) -> tuple[int, dict]:
    with tempfile.TemporaryDirectory() as tmp:
        ws = Path(tmp) / "ws"
        ws.mkdir()
        for name, text in (files or {}).items():
            (ws / name).parent.mkdir(parents=True, exist_ok=True)
            (ws / name).write_text(text)
        out = Path(tmp) / "out"
        env = {
            "GITHUB_WORKSPACE": str(ws),
            "HOSTNAME": "job-ctr",
            "GITHUB_OUTPUT": str(out),
            "GITHUB_REPOSITORY": REPO,
            "GITHUB_SHA": SHA,
            "GITHUB_REF": ref,
            "RUNNER_TEMP": str(Path(tmp) / "runner-temp"),
            **tools.env,
        }
        event = dict(EVENT)
        if event_name == "pull_request":
            head = {"repo": {"full_name": tools.head_repo or REPO}}
            if tools.head_ref:
                head |= {"ref": tools.head_ref, "sha": tools.head_sha}
            event["pull_request"] = {
                "number": 1,
                "head": head,
                "base": {"sha": tools.pr_base, "ref": "main"},
            }
            event["repository"] = {**event.get("repository", {}), "private": tools.private}
        if tools.before is not None:
            event["before"] = tools.before
        if cron:
            event["schedule"] = cron
        if tools.inputs is not None:
            event["inputs"] = tools.inputs
        rc = check.run(event_name, event, env, tools)
        text = out.read_text() if out.exists() else ""
        lines = text.splitlines()
        plan = json.loads(lines[1]) if len(lines) > 1 else {}
        return rc, plan


IMAGE = {"Containerfile": "FROM quay.io/ubi/ubi10:latest\nRUN true\n"}
SARIF = {"codeql-results.sarif": '{"runs": [{}]}', "semgrep.sarif": '{"runs": [{}]}'}
PYPI = {"pyproject.toml": '[tool.sdlc]\npublish = "pypi"\n'}


def refusal(event_name: str, tools: FakeTools, **kwargs: Any) -> str:
    """The message of the CannotRunError `go` raises, or a failed assertion."""
    try:
        go(event_name, tools, **kwargs)
    except CannotRunError as exc:
        return str(exc)
    raise AssertionError("expected a refusal (exit 2)")


def uploads(tools: FakeTools) -> list[tuple[str, str, bytes | None]]:
    return [c for c in tools.calls if c[1].endswith("/code-scanning/sarifs")]


def test_other_events_are_refused() -> None:
    for event_name in ("issues", "pull_request_target", "pull_request_review_comment"):
        t = FakeTools()
        assert event_name in refusal(event_name, t)
        assert not t.argvs and not t.calls


def test_pull_request() -> None:
    t = FakeTools()
    rc, plan = go("pull_request", t, files=IMAGE, ref="refs/pull/1/merge")
    assert rc == 0 and plan["image"] is False and plan["release"] is None
    assert plan["write"] is False and gated(t) and "candidate" not in plan
    assert [c[1] for c in t.calls] == [f"/repos/{REPO}/pulls/1/files?per_page=100&page=1"]


def skipped(t: FakeTools) -> set[str]:
    return set(t.launched[0][1].get("SDLC_SKIP", "").split(",")) - {""}


def test_pull_request_test_builds_only_when_the_image_inputs_change() -> None:
    t = FakeTools()
    go("pull_request", t, files=IMAGE, ref="refs/pull/1/merge")
    assert set(check.CONTAINER_GATES) <= skipped(t), "a code-only PR built the image"
    for name in (
        "Containerfile",
        "images/Containerfile.base",
        "Dockerfile",
        ".containerignore",
        "uv.lock",
        "web/package-lock.json",
        "requirements-dev.txt",
    ):
        t = FakeTools()
        t.pr_files = [{"filename": "README.md"}, {"filename": name}]
        go("pull_request", t, files=IMAGE, ref="refs/pull/1/merge")
        assert not skipped(t), name
    t = FakeTools()
    t.pr_files = [{"filename": "new/Containerfile", "previous_filename": "Containerfile"}]
    go("pull_request", t, files=IMAGE, ref="refs/pull/1/merge")
    assert not skipped(t), "a renamed Containerfile is a change to it"


def pr_build_paths(*globs: str) -> dict[str, str]:
    """The IMAGE repo, with [tool.sdlc.image] pr-build-paths in its sdlc.toml."""
    listed = ", ".join(f'"{g}"' for g in globs)
    return {**IMAGE, "sdlc.toml": f"[tool.sdlc.image]\npr-build-paths = [{listed}]\n"}


def test_pr_build_paths_add_to_the_image_inputs() -> None:
    """#186: an image that copies deps/ in test-builds on a deps/-only pull request,
    but only when the repo says so; the default inputs still count."""
    for files, changed, builds in (
        (IMAGE, "deps/openbao.tgz", False),
        (pr_build_paths("deps/**", "rootfs/**"), "deps/openbao.tgz", True),
        (pr_build_paths("deps/**", "rootfs/**"), "rootfs/etc/.hidden", True),
        (pr_build_paths("deps/**", "rootfs/**"), "src/deps/a.py", False),
        (pr_build_paths("deps/**", "rootfs/**"), "src/app.py", False),
        (pr_build_paths("scripts/*.sh"), "scripts/build.sh", True),
        (pr_build_paths("scripts/*.sh"), "scripts/lib/x.sh", False),
        (pr_build_paths("deps/**"), "uv.lock", True),
    ):
        t = FakeTools()
        t.pr_files = [{"filename": "README.md"}, {"filename": changed}]
        go("pull_request", t, files=files, ref="refs/pull/1/merge")
        assert (not skipped(t)) is builds, (changed, files.get("sdlc.toml"))
    t = FakeTools()
    t.pr_files = [{"filename": "vendor/x", "previous_filename": "deps/x"}]
    go("pull_request", t, files=pr_build_paths("deps/**"), ref="refs/pull/1/merge")
    assert not skipped(t), "a file renamed out of deps/ is a change to deps/"


EXTRAS = {
    **IMAGE,
    "scripts/opencv/Containerfile": "FROM quay.io/ubi/ubi10:latest\n",
    "scripts/model/Containerfile": "FROM scratch\n",
    "scripts/model/export.json": "{}\n",
    "sdlc.toml": (
        '[[tool.sdlc.images]]\nname = "demo-opencv"\n'
        'containerfile = "scripts/opencv/Containerfile"\n'
        '[[tool.sdlc.images]]\nname = "demo-model"\n'
        'containerfile = "scripts/model/Containerfile"\ncontext = "./scripts/model"\n'
    ),
}


def test_pull_request_test_builds_the_extra_images_when_their_inputs_change() -> None:
    """a2449: trentina 6.44.0's trentina-opencv Containerfile was first built at
    release. A PR that changes an extra image's Containerfile, or a file in its own
    context, runs container-build-images; one that changes neither leaves it to release."""
    extras = {REPO: ("demo-opencv", "demo-model")}
    with mock.patch.dict(_core.EXTRA_IMAGES, extras):
        for changed, builds in (
            ("scripts/opencv/Containerfile", True),
            ("scripts/model/Containerfile", True),
            ("scripts/model/export.json", True),
            ("scripts/opencv/notes.md", False),
            ("scripts/modelx/a.json", False),
            ("src/app.py", False),
        ):
            t = FakeTools()
            t.pr_files = [{"filename": "README.md"}, {"filename": changed}]
            go("pull_request", t, files=EXTRAS, ref="refs/pull/1/merge")
            assert ("container-build-images" not in skipped(t)) is builds, changed
            assert (not skipped(t)) is builds, changed


def unchanged(t: FakeTools) -> set[str]:
    return set(t.launched[0][1].get("SDLC_SKIP_IMAGES", "").split(",")) - {""}


# trentina's shape: an extra image whose context is the whole repo, built from what
# its Containerfile copies in.
OPENCV_CF = (
    "FROM quay.io/hummingbird/python:3.14-builder AS build\n"
    "COPY container/build-requirements.txt /tmp/\n"
    "COPY pyproject.toml uv.lock ./\n"
    "ARG OPENCV_VERSION=5.1.0\n"
    "COPY scripts/opencv/package_note.py /tmp/package_note.py\n"
    'COPY ["notes dir/", "/notes/"]\n'
    "COPY --chmod=0644 static/*.css /css/\n"
    "ADD https://example.com/opencv.tgz /tmp/\n"
    "RUN --mount=type=bind,source=vendor/wheels,target=/w --mount=type=cache,target=/c true\n"
    "FROM scratch\n"
    "COPY --from=build /usr/lib64/python3.14/site-packages/cv2/ /cv2/\n"
)
WHOLE_REPO = {
    **EXTRAS,
    "scripts/opencv/Containerfile": OPENCV_CF,
    "scripts/opencv/package_note.py": "",
    "sdlc.toml": (
        '[[tool.sdlc.images]]\nname = "demo-opencv"\n'
        'containerfile = "scripts/opencv/Containerfile"\ncontext = "."\n'
        '[[tool.sdlc.images]]\nname = "demo-model"\n'
        'containerfile = "scripts/model/Containerfile"\ncontext = "./scripts/model"\n'
    ),
}


def test_pull_request_builds_only_the_extra_images_whose_inputs_changed() -> None:
    """sdlc#385: a PR that touched any image built every extra one, so each trentina
    PR compiled OpenCV for eight minutes. Now container-build-images builds an extra
    image only when its own inputs changed: its Containerfile, its context directory,
    or, for a context of `.`, what its COPY, ADD and RUN --mount read."""
    extras = {REPO: ("demo-opencv", "demo-model")}
    with mock.patch.dict(_core.EXTRA_IMAGES, extras):
        for changed, gates, skip in (
            ("Containerfile", True, {"demo-opencv", "demo-model"}),
            ("scripts/opencv/package_note.py", True, {"demo-model"}),
            ("scripts/opencv/Containerfile", True, {"demo-model"}),
            ("uv.lock", True, {"demo-model"}),
            ("container/build-requirements.txt", True, {"demo-model"}),
            ("notes dir/a.md", True, {"demo-model"}),
            ("static/site.css", True, {"demo-model"}),
            ("vendor/wheels/x.whl", True, {"demo-model"}),
            ("scripts/model/export.json", True, {"demo-opencv"}),
            ("src/app.py", False, set()),
            ("scripts/opencv/README.md", False, set()),
            ("static.css", False, set()),
        ):
            t = FakeTools()
            t.pr_files = [{"filename": "README.md"}, {"filename": changed}]
            go("pull_request", t, files=WHOLE_REPO, ref="refs/pull/1/merge")
            assert (not skipped(t)) is gates, changed
            assert unchanged(t) == skip, (changed, unchanged(t))
        t = FakeTools()
        t.pr_files = [{"filename": "x.py", "previous_filename": "scripts/opencv/package_note.py"}]
        go("pull_request", t, files=WHOLE_REPO, ref="refs/pull/1/merge")
        assert unchanged(t) == {"demo-model"}, "a file renamed away is a change to it"


def test_extra_image_build_args_count_the_config() -> None:
    """An entry's build-args are written in the config, so a config change builds it."""
    entry = WHOLE_REPO["sdlc.toml"].replace('context = "."', 'context = "."\nbuild-args = "A=1"')
    with mock.patch.dict(_core.EXTRA_IMAGES, {REPO: ("demo-opencv", "demo-model")}):
        t = FakeTools()
        t.pr_files = [{"filename": "Containerfile"}, {"filename": "sdlc.toml"}]
        go("pull_request", t, files={**WHOLE_REPO, "sdlc.toml": entry}, ref="refs/pull/1/merge")
        assert unchanged(t) == {"demo-model"}, unchanged(t)


def test_pr_build_paths_must_be_globs_inside_the_repo() -> None:
    for toml in (
        'pr-build-paths = "deps/**"',
        "pr-build-paths = [1]",
        'pr-build-paths = [""]',
        'pr-build-paths = ["/etc/**"]',
        'pr-build-paths = ["../other/**"]',
        'pr-build-paths = ["deps/../../x"]',
        'pr-build-paths = ["deps\\\\x"]',
        "pr-build-paths = [" + ", ".join(f'"d{n}/**"' for n in range(51)) + "]",
    ):
        files = {**IMAGE, "sdlc.toml": f"[tool.sdlc.image]\n{toml}\n"}
        assert "pr-build-paths" in refusal("pull_request", FakeTools(), files=files), toml


def test_pull_request_whose_files_cannot_be_read_test_builds() -> None:
    t = FakeTools()
    t.pr_files = None
    go("pull_request", t, files=IMAGE, ref="refs/pull/1/merge")
    assert not skipped(t)
    t = FakeTools()
    t.pr_files = [{"filename": f"src/{n}.py"} for n in range(100)]  # a full page, then none
    go("pull_request", t, files=IMAGE, ref="refs/pull/1/merge")
    assert not skipped(t), "only a short page ends the listing"


def merged(
    tested_tree: str, conclusion: str = "success", number: int = 7, base: str = "main"
) -> FakeTools:
    """SHA merged pull request #7 (head e..., tree c..., the same as SHA's).

    Its newest check concluded `conclusion` and logged that it tested `tested_tree`
    for pull request `number` into `base`.
    """
    p = pr(ref="fix/x")
    p["head"]["sha"] = "e" * 40
    t = FakeTools(prs=[p])
    t.trees = {SHA: "c" * 40, "e" * 40: "c" * 40}
    t.jobs = [{"id": 90, "name": check.REQUIRED_CHECK, "conclusion": conclusion}]
    t.logs = {90: logged("== gates", tested_line(tested_tree, number, base), "ok")}
    return t


def test_push_of_a_tree_its_pr_passed_runs_no_gates() -> None:
    t = merged("c" * 40)
    rc, plan = go("push", t, files=IMAGE)
    assert rc == 0 and plan["image"] is False and not gated(t)


def test_push_gates_when_the_tree_or_the_check_differs() -> None:
    for t in (merged("d" * 40), merged("c" * 40, "failure"), FakeTools()):
        rc, _ = go("push", t, files=IMAGE)
        assert rc == 0 and gated(t)


def test_push_gates_when_the_token_may_not_list_actions_runs() -> None:
    # local-release.sh's App token on a private repo: 403, no evidence, every gate.
    t = merged("c" * 40)
    t.runs_status = 403
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc, plan = go("push", t, files=IMAGE)
    assert rc == 0 and gated(t), plan
    assert "may not read crunchtools/demo's Actions runs (403); no PR evidence" in out.getvalue()


def test_push_gates_when_the_token_may_not_list_the_commits_pulls() -> None:
    # A private repo whose ci.yml predates `pull-requests: read` on check (a2174):
    # 403, no PR evidence, no release, every gate.
    for t in (merged("c" * 40), FakeTools(prs=[pr()])):
        t.pulls_status = 403
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc, plan = go("push", t, files=IMAGE)
        assert rc == 0 and gated(t) and plan["release"] is None and plan["image"] is False, plan
        assert (
            "may not read crunchtools/demo's pull requests (403); no PR evidence" in out.getvalue()
        )


def test_push_other_commits_pulls_failures_are_still_a_2() -> None:
    for status in (401, 404, 500):
        t = merged("c" * 40)
        t.pulls_status = status
        msg = refusal("push", t, files=IMAGE)
        assert f"answered {status}" in msg and "/pulls" in msg, (status, msg)
    # A rate limit's 403 is retried, never read as a missing permission.
    t = FakeTools(prs=[pr()])
    t.pulls_status, t.pulls_said = 403, b'{"message": "API rate limit exceeded"}'
    msg = refusal("push", t, files=IMAGE)
    assert "answered 403" in msg and "rate limit" in msg, msg


def test_push_other_actions_runs_failures_are_still_a_2() -> None:
    for status in (401, 404, 500):
        t = merged("c" * 40)
        t.runs_status = status
        msg = refusal("push", t, files=IMAGE)
        assert f"answered {status}" in msg and "/actions/runs?" in msg, (status, msg)


def test_push_image_repo_builds_only_a_release() -> None:
    rc, plan = go("push", FakeTools(), files=IMAGE)
    assert rc == 0 and plan["image"] is False and plan["release"] is None and not plan["write"]
    rc, plan = go("push", FakeTools(prs=[pr()]), files=IMAGE)
    assert rc == 0 and plan["image"] is True and plan["release"]["version"] == "1.2.3"


def test_rebuilds_publish_only_a_release_commit() -> None:
    for cron in (check.WEEKLY, check.POLL):
        for tags in ("", f"{SHA}\trefs/tags/nightly\n", f"{'f' * 40}\trefs/tags/v1.2\n"):
            t = FakeTools()
            t.tags, t.base = tags, DIGEST_B
            plan = go("schedule", t, files=IMAGE, cron=cron)[1]
            assert plan["image"] is False and check._tagged.REBUILD not in plan, (cron, tags)
        t = FakeTools()
        t.tags, t.base = f"{'f' * 40}\trefs/tags/v1.2.3\n{SHA}\trefs/tags/v1.2.3^{{}}\n", DIGEST_B
        plan = go("schedule", t, files=IMAGE, cron=cron)[1]
        assert plan["image"] is True, "an annotated tag"
        assert check._tagged.REBUILD not in plan, "a tagged head is rebuilt as itself"


BOOT = {"pyproject.toml": '[tool.sdlc.image]\ncontract-test = "true"\n'}
LAST_RELEASE = "f" * 40  # the last release's commit, which the head is past
PAST = f"{'e' * 40}\trefs/tags/v1.2.2\n{LAST_RELEASE}\trefs/tags/v1.2.3\n{SHA}\trefs/tags/nightly\n"


def test_a_schedule_past_the_last_release_rebuilds_that_release() -> None:
    """S4: the head is past v1.2.3, so the schedule plans v1.2.3's commit, never the head."""
    for cron in (check.WEEKLY, check.POLL):
        t = FakeTools()
        t.tags, t.base, t.tag_files = PAST, DIGEST_B, {**IMAGE, **BOOT}
        rc, plan = go("schedule", t, files=IMAGE, cron=cron)
        assert rc == 0 and plan["image"] is True and plan["boot"] is True, cron
        assert plan[check._tagged.REBUILD] == {"version": "1.2.3", "sha": LAST_RELEASE}, plan
        fetched = [a for a in t.argvs if a[:2] == ["git", "fetch"]]
        assert ["git", "fetch", "-q", "--depth=1", "origin", LAST_RELEASE] in fetched, fetched


def test_a_poll_past_the_last_release_asks_the_tags_parent() -> None:
    """The poll reads the tag's Containerfile, not the head's: main may name another base."""
    t = FakeTools()
    t.tags, t.tag_files = PAST, {"Containerfile": "FROM quay.io/ubi/ubi9:latest\n"}
    plan = go("schedule", t, files=IMAGE, cron=check.POLL)[1]
    assert plan["image"] is False and check._tagged.REBUILD not in plan, "the parent did not move"
    assert "docker://quay.io/ubi/ubi9:latest" in [a[-1] for a in t.argvs if a[0] == "skopeo"]
    assert "docker://quay.io/ubi/ubi10:latest" not in [a[-1] for a in t.argvs]


def test_a_schedule_past_a_release_with_no_image_plans_none() -> None:
    t = FakeTools()
    t.tags, t.base, t.tag_files = PAST, DIGEST_B, {"README.md": "x\n"}
    plan = go("schedule", t, files=IMAGE, cron=check.WEEKLY)[1]
    assert plan["image"] is False and check._tagged.REBUILD not in plan


def test_a_schedule_refuses_a_last_release_no_one_trusted_tagged() -> None:
    """The tag's commit may be on no reviewed branch: a writer's tag is never built."""
    t = FakeTools()
    t.tags, t.base, t.tag_files, t.tag_maker = PAST, DIGEST_B, IMAGE, "a-writer"
    msg = refusal("schedule", t, files=IMAGE, cron=check.WEEKLY)
    assert "rebuild v1.2.3 refused" in msg and "a-writer" in msg, msg
    fetched = [a[-1] for a in t.argvs if a[:2] == ["git", "fetch"]]
    assert LAST_RELEASE not in fetched, "its tree was fetched"


def test_a_push_past_the_last_release_builds_nothing() -> None:
    """Only a schedule rebuilds a release: a push with no release merge plans no image."""
    t = FakeTools()
    t.tags, t.tag_files = PAST, IMAGE
    plan = go("push", t, files=IMAGE)[1]
    assert plan["image"] is False and check._tagged.REBUILD not in plan
    assert not any(f"/repos/{REPO}/tags?" in c[1] for c in t.calls), "a push lists no tags"


def test_push_no_containerfile() -> None:
    assert go("push", FakeTools())[1]["image"] is False


def test_push_other_branch_is_not_default() -> None:
    assert go("push", FakeTools(), files=IMAGE, ref="refs/heads/topic")[1]["image"] is False


def test_release_merge() -> None:
    rc, plan = go("push", FakeTools(prs=[pr()]), files=PYPI)
    assert rc == 0 and plan["release"] == {"version": "1.2.3", "publish": "pypi"}
    assert plan["write"] is True and plan["image"] is False


def test_release_without_publish() -> None:
    plan = go("push", FakeTools(prs=[pr()]), files={"pyproject.toml": "[tool.sdlc]\n"})[1]
    assert plan["release"]["publish"] == ""


def test_not_a_release() -> None:
    for prs in (
        [pr(user="someone")],
        [pr(ref="feature/x")],
        [pr(ref="ashigaru/release-1.2")],
        [pr(ref="ashigaru/release-01.2.3")],
        [pr(repo="evil/fork")],
        [{**pr(), "merged_at": None}],
        [pr(), pr()],
        [],
    ):
        plan = go("push", FakeTools(prs=prs), files=PYPI)[1]
        assert plan["release"] is None and plan["write"] is False, prs


def test_weekly() -> None:
    t = FakeTools()
    rc, plan = go("schedule", t, files={**IMAGE, **PYPI}, cron=check.WEEKLY)
    assert rc == 0 and plan["weekly"] is True and plan["image"] is True
    # A clean report still goes to `write`: it closes the alert issue.
    assert plan["audit"]["dependencies"][0]["vulns"] == [] and plan["write"] is True
    assert ("PUT", f"/repos/{REPO}/actions/workflows/ci.yml/enable", None) in t.calls
    assert not gated(t)


def test_scheduled_audit_names_head_as_base() -> None:
    """The scheduled audit's base is HEAD, so a pip-audit exception covers what main locks."""
    t = FakeTools()
    go("schedule", t, files=PYPI, cron=check.WEEKLY)
    audits = [env for command, env in t.launched if command == "pip-audit"]
    assert audits and audits[0].get("SDLC_DIFF_BASE") == SHA, audits


def test_poll_audits() -> None:
    """The 6-hourly run audits too: the weekly one alone is lost when GitHub drops it."""
    t = FakeTools()
    t.audit_rc = 1
    rc, plan = go("schedule", t, files=PYPI, cron=check.POLL)
    assert rc == 0 and plan["weekly"] is False and plan["write"] is True
    assert plan["audit"]["dependencies"][0]["vulns"][0]["id"] == "CVE-1"
    assert not any(c[0] == "PUT" for c in t.calls), "the keepalive stays weekly"


def test_weekly_audit_found() -> None:
    t = FakeTools()
    t.audit_rc = 1
    plan = go("schedule", t, files=PYPI, cron=check.WEEKLY)[1]
    assert plan["audit"]["dependencies"][0]["vulns"][0]["id"] == "CVE-1"
    assert plan["write"] is True


def audit_of(deps: list[dict]) -> str:
    return f"{check.AUDIT_REPORT}{json.dumps({'dependencies': deps})}\n"


def test_big_audit_keeps_only_the_vulnerable() -> None:
    clean = [
        {"name": f"pkg{i}", "version": "1.0", "vulns": [], "pad": "x" * 200} for i in range(6000)
    ]
    bad = {"name": "foo", "version": "1.0", "vulns": [{"id": "CVE-1", "fix_versions": ["2.0"]}]}
    t = FakeTools()
    t.audit_out = audit_of([*clean, bad])
    rc, plan = go("schedule", t, files={"pyproject.toml": "[project]\n"}, cron=check.WEEKLY)
    assert rc == 0 and plan["audit"]["dependencies"] == [bad]


def test_small_audit_is_left_whole() -> None:
    deps = [{"name": "foo", "version": "1.0", "vulns": []}]
    t = FakeTools()
    t.audit_out = audit_of(deps)
    _, plan = go("schedule", t, files={"pyproject.toml": "[project]\n"}, cron=check.WEEKLY)
    assert plan["audit"]["dependencies"] == deps


def test_audit_too_big_even_when_cut_cannot_run() -> None:
    vuln = {"id": "CVE-1", "fix_versions": ["x" * 1000]}
    deps = [{"name": f"p{i}", "version": "1", "vulns": [vuln] * 10} for i in range(100)]
    t = FakeTools()
    t.audit_out = audit_of(deps)
    msg = refusal("schedule", t, files={"pyproject.toml": "[project]\n"}, cron=check.WEEKLY)
    assert "bytes" in msg


def test_oversized_plan_without_an_audit_cannot_run() -> None:
    """The cap holds with no audit to cut: an oversized plan is a 2, not a lost output."""
    plan = {"image": False, "release": {"version": "x" * (check.PLAN_LIMIT + 1)}, "audit": None}
    msg = ""
    try:
        check.fit(plan)
    except CannotRunError as exc:
        msg = str(exc)
    assert "bytes" in msg, "an oversized plan with no audit must not pass"


def test_weekly_no_python_project_audits_nothing() -> None:
    t = FakeTools()
    plan = go("schedule", t, files=IMAGE, cron=check.WEEKLY)[1]
    assert plan["audit"] is None and plan["write"] is False and not gated(t, "pip-audit")


def test_skip_python_stack_audits_nothing() -> None:
    """skip-stacks = ["python"] is no Python project to audit, on either scheduled run."""
    skip = {**IMAGE, "pyproject.toml": '[tool.sdlc]\nskip-stacks = ["python"]\n'}
    for cron in (check.POLL, check.WEEKLY):
        t = FakeTools()
        t.audit_rc = 2  # pip-audit with no uv.lock to read
        rc, plan = go("schedule", t, files=skip, cron=cron)
        assert rc == 0 and plan["audit"] is None and not gated(t, "pip-audit"), cron


def test_weekly_audit_without_a_report_cannot_run() -> None:
    for out in (
        "Found 1\n",
        f"{check.AUDIT_REPORT}not json\n",
        f'{check.AUDIT_REPORT}{{"x": 1}}\n',
    ):
        t = FakeTools()
        t.audit_out = out
        try:
            go("schedule", t, files=PYPI, cron=check.WEEKLY)
        except CannotRunError:
            continue
        raise AssertionError(f"an audit with no report must not pass: {out!r}")


def test_weekly_audit_cannot_run() -> None:
    t = FakeTools()
    t.audit_rc = 2
    try:
        go("schedule", t, files=PYPI, cron=check.WEEKLY)
    except CannotRunError:
        return
    raise AssertionError("an audit that could not run must not pass")


def test_poll_moved() -> None:
    t = FakeTools()
    t.base = DIGEST_B
    rc, plan = go("schedule", t, files=IMAGE, cron=check.POLL)
    assert rc == 0 and plan["image"] is True and plan["weekly"] is False and not plan["write"]
    assert [
        "skopeo",
        "inspect",
        "--format",
        "{{.Digest}}",
        "docker://quay.io/ubi/ubi10:latest",
    ] in (t.argvs)
    assert ["skopeo", "inspect", "docker://quay.io/crunchtools/demo:latest"] in t.argvs
    assert not any(c[0] == "PUT" for c in t.calls)


def test_poll_unchanged() -> None:
    assert go("schedule", FakeTools(), files=IMAGE, cron=check.POLL)[1]["image"] is False


def test_poll_rebuilds_a_published_image_with_no_base_label() -> None:
    """A published :latest that inspects with no base.digest label (built before the image
    job stamped one) has moved: only a rebuild stamps it, so the poll plans one (a2657)."""
    for answer in ({"Labels": {}}, {"Labels": None}, {"Labels": {"other": "x"}}):
        t = FakeTools()
        t.published = (0, json.dumps(answer))
        rc, plan = go("schedule", t, files=IMAGE, cron=check.POLL)
        assert rc == 0 and plan["image"] is True and _parent.POLL not in plan, (answer, plan)


def test_poll_unreadable() -> None:
    cases: list[Callable[[FakeTools], None]] = [
        lambda t: setattr(t, "base", None),
        lambda t: setattr(t, "published", (1, "")),
        lambda t: setattr(t, "published", (0, "not json")),
        lambda t: setattr(t, "published", (0, "[]")),
        lambda t: setattr(t, "published", (0, '{"Labels": "x"}')),
    ]
    for breakit in cases:
        t = FakeTools()
        breakit(t)
        try:
            go("schedule", t, files=IMAGE, cron=check.POLL)
        except CannotRunError:
            continue
        raise AssertionError("an unreadable digest must be a 2, never a quiet false")


BASES = {  # the three ways a final FROM names its parent
    "tag": "quay.io/hummingbird/python:3.14",
    "digest": f"quay.io/hummingbird/python@{DIGEST_A}",
    "tag@digest": f"quay.io/hummingbird/python:3.14@{DIGEST_A}",
}


def test_the_poll_reads_a_tag_digest_and_tag_at_digest_base_with_and_without_a_login() -> None:
    """A tag is resolved at the registry; a pin is the parent, compared as written with
    no registry call and no login for it, since skopeo refuses tag@digest (a2649). The
    published label is read either way, with the login when the image job holds one."""
    img = _core.Image("demo", {})
    for shape, base in BASES.items():
        for auth in (None, Path("/run/auth.json")):
            for built_on, want in ((DIGEST_A, False), (DIGEST_B, True)):
                t = FakeTools()
                t.built_on = built_on
                with tempfile.TemporaryDirectory() as tmp:
                    (Path(tmp) / "Containerfile").write_text(f"FROM {base}\nRUN true\n")
                    got = _parent.moved(t, Path(tmp), img, auth)
                case = (shape, auth, built_on)
                assert got is want, case
                asked = [a for a in t.argvs if "--format" in a]
                assert bool(asked) is (shape == "tag"), (case, asked)
                for argv in t.argvs:
                    assert ("--authfile" in argv) is (auth is not None), (case, argv)


def test_a_poll_compares_a_pinned_base_in_the_plan() -> None:
    """The trentina shape end to end: a tag@digest final FROM plans nothing when the
    published image was built on that digest, and a rebuild when it was not."""
    files = {"Containerfile": f"FROM {BASES['tag@digest']}\nRUN true\n"}
    t = FakeTools()
    rc, plan = go("schedule", t, files=files, cron=check.POLL)
    assert rc == 0 and plan["image"] is False, plan
    t = FakeTools()
    t.built_on = DIGEST_B
    rc, plan = go("schedule", t, files=files, cron=check.POLL)
    assert rc == 0 and plan["image"] is True and _parent.POLL not in plan, plan


def test_a_pinned_login_only_parent_needs_no_login_to_compare() -> None:
    """The pin is read from the Containerfile, so registry.redhat.io is no reason to defer."""
    files = {"Containerfile": f"FROM registry.redhat.io/rhel10/rhel-bootc:10.1@{DIGEST_A}\n"}
    t = FakeTools()
    plan = go("schedule", t, files=files, cron=check.POLL)[1]
    assert plan["image"] is False and _parent.POLL not in plan, plan
    assert [a[-1] for a in t.argvs if a[0] == "skopeo"] == [
        "docker://quay.io/crunchtools/demo:latest"
    ], "read more than the published label"


def test_a_malformed_pin_cannot_be_compared() -> None:
    files = {"Containerfile": "FROM quay.io/hummingbird/python:3.14@sha256:abc\n"}
    try:
        go("schedule", FakeTools(), files=files, cron=check.POLL)
    except CannotRunError:
        return
    raise AssertionError("a pin that is not a sha256 digest must be a 2")


def test_poll_no_containerfile() -> None:
    t = FakeTools()
    assert go("schedule", t, cron=check.POLL)[1]["image"] is False
    assert not [a for a in t.argvs if a[0] != "git"], "polled with no Containerfile"


def test_poll_final_stage() -> None:
    text = "ARG B=reg/x:1\nFROM reg/builder:9 AS build\nFROM ${B} AS mid\nFROM mid\n"
    assert _core.final_base(text) == "reg/x:1"
    assert _core.final_base("FROM scratch\n") is None


RHEL = {"Containerfile": "FROM registry.redhat.io/rhel10/rhel-bootc\nRUN true\n"}


def test_a_poll_leaves_a_login_only_parent_to_the_image_job() -> None:
    """check holds no secret: registry.redhat.io is compared by image, which logs in (a2610)."""
    t = FakeTools()
    rc, plan = go("schedule", t, files=RHEL, cron=check.POLL)
    assert rc == 0 and plan["image"] is True and plan[_parent.POLL] is True
    assert not [a for a in t.argvs if a[0] == "skopeo"], "inspected without a login"


def test_a_poll_past_the_last_release_leaves_its_login_only_parent_to_image() -> None:
    t = FakeTools()
    t.tags, t.tag_files = PAST, RHEL
    plan = go("schedule", t, files=IMAGE, cron=check.POLL)[1]
    assert plan["image"] is True and plan[_parent.POLL] is True
    assert plan[check._tagged.REBUILD]["version"] == "1.2.3"
    assert not [a for a in t.argvs if a[0] == "skopeo"], "inspected without a login"


def test_a_moved_parent_rebuilds_without_asking_image_to_compare() -> None:
    """One moved parent rebuilds them all, so image need not compare the login-only one."""
    files = {**RHEL, "Containerfile.base": IMAGE["Containerfile"]}
    files["pyproject.toml"] = (
        '[[tool.sdlc.images]]\nname = "demo-base"\ncontainerfile = "Containerfile.base"\n'
    )
    t = FakeTools()
    t.base = DIGEST_B
    plan = go("schedule", t, files=files, cron=check.POLL)[1]
    assert plan["image"] is True and _parent.POLL not in plan
    t = FakeTools()
    plan = go("schedule", t, files=files, cron=check.POLL)[1]
    assert plan["image"] is True and plan[_parent.POLL] is True, "the anonymous one did not move"


def test_the_weekly_rebuild_of_a_login_only_parent_needs_no_compare() -> None:
    t = FakeTools()
    plan = go("schedule", t, files=RHEL, cron=check.WEEKLY)[1]
    assert plan["image"] is True and _parent.POLL not in plan
    assert not [a for a in t.argvs if a[0] == "skopeo"]


def test_gate_failure_still_plans() -> None:
    for code, want in ((1, 1), (2, 2), (3, 2)):
        rc, plan = go("push", FakeTools(gate_rc=code, prs=[pr()]), files={**IMAGE, **PYPI})
        assert rc == want and plan["image"] is True and plan["release"]["version"] == "1.2.3"


def test_dispatch_gates_and_plans_nothing() -> None:
    t = FakeTools()
    rc, plan = go("workflow_dispatch", t, files=IMAGE)
    assert rc == 0 and plan["image"] is False and plan["release"] is None and not plan["write"]
    assert gated(t)


def test_a_bare_default_branch_dispatch_plans_pages_and_no_other_does() -> None:
    """`pages` on a dispatch only when it is bare (no version) and on the default branch."""
    site = {"sdlc.toml": '[tool.sdlc.pages]\nname = "site"\n'}
    _, plan = go("workflow_dispatch", FakeTools(), files=site)
    assert plan["pages"] is True
    versioned = FakeTools()
    versioned.inputs = {"version": "1.2.3"}
    _, plan = go("workflow_dispatch", versioned, files=site)
    assert plan["pages"] is False
    _, plan = go("workflow_dispatch", FakeTools(), files=site, ref="refs/heads/topic")
    assert plan["pages"] is False
    _, plan = go("workflow_dispatch", FakeTools(), files=IMAGE)
    assert plan["pages"] is False  # no [tool.sdlc.pages]: no site to publish


def test_a_version_dispatch_with_its_branch_gates() -> None:
    t = FakeTools()
    t.inputs = {"version": "1.2.3"}
    rc, _ = go("workflow_dispatch", t)
    assert rc == 0 and gated(t)


RELEASABLE = {
    "pyproject.toml": '[project]\nname = "demo"\nversion = "6.32.0"\n',
    "CHANGELOG.md": "# Changelog\n\n## [Unreleased]\n\n### Fixed\n\n- a thing\n\n"
    "## [6.32.0] - 2026-11-26\n",
}


def test_a_version_dispatch_without_its_branch_gates_when_write_can_make_the_commit() -> None:
    """#299: with no chore/release-X.Y.Z, `write` makes the release commit itself."""
    t = FakeTools()
    t.inputs = {"version": "6.33.0"}
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc, _ = go("workflow_dispatch", t, files=RELEASABLE)
    assert rc == 0 and gated(t)
    assert "write will make the release commit" in out.getvalue()


def test_a_version_dispatch_write_could_not_release_is_refused_before_any_gate() -> None:
    """#299: `write` said this after half an hour of `check`; now nothing runs first."""
    empty = {**RELEASABLE, "CHANGELOG.md": "# Changelog\n\n## [Unreleased]\n\n## [6.32.0]\n"}
    for files, why in (
        ({}, "the tree states no version"),
        (empty, "nothing under ## [Unreleased] to release"),
        (RELEASABLE, "6.31.0 is older than 6.32.0"),
    ):
        t = FakeTools()
        t.inputs = {"version": "6.31.0" if "older" in why else "6.33.0"}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc, plan = go("workflow_dispatch", t, files=files)
        assert rc == 1 and not t.launched and plan["release"] is None, why
        assert "has no branch chore/release-6.3" in out.getvalue(), out.getvalue()
        assert f"and no release commit: {why}" in out.getvalue(), out.getvalue()


def fragment_tree(files: dict[str, str]) -> tuple[bool, str]:
    """`check.fragments_refused` over a checkout holding `files`; its verdict and stdout."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name, text in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            return check.fragments_refused(root), out.getvalue()


def test_fragments_refused_is_false_without_changelog_d_or_with_a_valid_fragment() -> None:
    assert fragment_tree({"CHANGELOG.md": "x"}) == (False, "")
    assert fragment_tree({"changelog.d/a.md": "Fixed\n- a thing\n"}) == (False, "")
    assert fragment_tree({"changelog.d/a.md": "### Security\nplain prose\n"}) == (False, "")


def test_a_fragment_naming_no_section_is_refused_by_name() -> None:
    refused_, out = fragment_tree({"changelog.d/oops.md": "Fixes\n- a thing\n"})
    assert refused_ and "::error::" in out and "changelog.d/oops.md" in out, out


def test_a_readme_in_changelog_d_is_ignored() -> None:
    assert fragment_tree({"changelog.d/README.md": "How to write one.\n"}) == (False, "")
    both = {"changelog.d/README.md": "x", "changelog.d/a.md": "Added\n- y\n"}
    assert fragment_tree(both) == (False, "")


def test_a_symlinked_fragment_is_refused_by_name_and_never_read() -> None:
    """A link to a secret is not followed, so no line of it reaches the log."""
    for linked in ("file", "directory"):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            secret = root / "secret.txt"
            secret.write_text("TOKEN=hunter2\n")
            if linked == "file":
                (root / "changelog.d").mkdir()
                (root / "changelog.d/a.md").symlink_to(secret)
            else:
                (root / "elsewhere").mkdir()
                (root / "elsewhere/b.md").write_text("TOKEN=hunter2\n")
                (root / "changelog.d").symlink_to(root / "elsewhere")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                refused = check.fragments_refused(root)
            said = out.getvalue()
            named = "changelog.d/a.md" if linked == "file" else "symlink: changelog.d\n"
            assert refused and named in said and "hunter2" not in said, (linked, said)
            assert check.tree_fragments(root) == [], linked


def test_a_version_dispatch_with_an_empty_unreleased_needs_a_fragment() -> None:
    empty = {**RELEASABLE, "CHANGELOG.md": "# Changelog\n\n## [Unreleased]\n\n## [6.32.0]\n"}
    for extra, rc in (({}, 1), ({"changelog.d/a.md": "Fixed\n- a thing\n"}, 0)):
        t = FakeTools()
        t.inputs = {"version": "6.33.0"}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            got, _ = go("workflow_dispatch", t, files={**empty, **extra})
        assert got == rc, out.getvalue()
        if rc:
            assert "nothing under ## [Unreleased] to release" in out.getvalue(), out.getvalue()


def test_a_hand_made_release_branch_holding_fragments_is_refused() -> None:
    """Its release never compiles them, so they would ship again in the next one."""
    for listed, rc in (
        (["changelog.d/README.md"], 0),
        (["changelog.d/README.md", "changelog.d/a.md"], 1),
    ):
        t = FakeTools()
        t.inputs = {"version": "1.2.3"}
        t.branch_fragments = listed
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            got, _ = go("workflow_dispatch", t, files=RELEASABLE)
        said = out.getvalue()
        assert (got == 1) == bool(rc), said
        assert ("changelog.d/a.md, which would ship again" in said) == bool(rc), said


def test_strays_in_changelog_d_are_refused() -> None:
    for name in ("changelog.d/foo.MD", "changelog.d/foo.markdown", "changelog.d/x/foo.md"):
        refused, said = fragment_tree({name: "Fixed\n- a\n"})
        assert refused and "is not a changelog fragment" in said, (name, said)


def test_a_heading_in_a_fragment_is_refused() -> None:
    refused, said = fragment_tree({"changelog.d/a.md": "Fixed\n- f\n## [Unreleased]\n- x\n"})
    assert refused and "holds a heading" in said, said


def test_a_release_branch_holding_a_fragment_is_refused() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "changelog.d").mkdir()
        (root / "changelog.d/a.md").write_text("Fixed\n- a\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            assert not check.fragments_refused(root)
            assert check.fragments_refused(root, release=True)
        assert "would ship again" in out.getvalue(), out.getvalue()


def test_a_version_dispatch_that_is_not_semver_is_refused_before_any_gate() -> None:
    for version in ("1.2", "1.2.3-rc1", "01.2.3"):
        t = FakeTools()
        t.inputs = {"version": version}
        with contextlib.redirect_stdout(io.StringIO()):
            rc, _ = go("workflow_dispatch", t)
        assert rc == 1 and not t.launched, version


def test_a_version_dispatch_whose_item_is_not_an_id_is_refused_before_any_gate() -> None:
    for item in ("2100", "A2100", "a2100 x", "(a2100)"):
        t = FakeTools()
        t.inputs = {"version": "1.2.3", "item": item}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc, _ = go("workflow_dispatch", t)
        assert rc == 1 and not t.launched, item
        assert f"::error::item is not aN: {item.strip()!r}" in out.getvalue(), out.getvalue()
    t = FakeTools()
    t.inputs = {"version": "1.2.3", "item": "a2100"}
    rc, _ = go("workflow_dispatch", t)
    assert rc == 0 and gated(t)


def test_a_rollback_or_bootstrap_dispatch_is_not_asked_for_a_branch() -> None:
    for inputs in (
        {"version": "9.9.9", "digest": DIGEST_A},
        {"version": "9.9.9", "bootstrap": True},
    ):
        t = FakeTools()
        t.inputs = inputs
        rc, _ = go("workflow_dispatch", t)
        assert rc == 0 and gated(t), inputs
        assert not any("/git/ref/heads/" in c[1] for c in t.calls), inputs


def test_a_branch_lookup_the_api_refuses_cannot_run() -> None:
    t = FakeTools()
    t.inputs = {"version": "1.2.3"}
    t.branches = {"chore/release-1.2.3": 500}
    assert "answered 500" in refusal("workflow_dispatch", t)
    assert not t.launched


RELEASED = "# Changelog\n\n## [Unreleased]\n\n## [1.2.3] - 2026-11-26\n\n- shipped\n"
MOVED = RELEASED + "- moved by a rebase (#979)\n"


def frozen(event_name: str, t: FakeTools, log: str, **kwargs: Any) -> tuple[int, str]:
    """`go` with this tree's CHANGELOG.md, base_log as the base's; the exit and stdout."""
    if t.base_log is None:
        t.base_log = RELEASED
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc, _ = go(event_name, t, files={"CHANGELOG.md": log}, **kwargs)
    return rc, out.getvalue()


def test_a_pull_request_adding_to_a_released_section_is_refused() -> None:
    """a2017: a rebase moved #979's Unreleased entry under 6.33.0, and nothing said so."""
    t = FakeTools()
    rc, out = frozen("pull_request", t, MOVED, ref="refs/pull/1/merge")
    assert rc == 1 and gated(t), out
    assert "this pull request adds to ## [1.2.3], which v1.2.3 released" in out, out
    assert "- moved by a rebase (#979). Move it to ## [Unreleased]." in out, out
    assert ["git", "show", f"{BASE_SHA}:CHANGELOG.md"] in t.argvs


def test_a_pull_request_whose_base_predates_the_release_is_refused_against_the_tag() -> None:
    """a2254: trentina's #1010 was opened before v6.37.0 and merged after it.

    Its base had no 6.37.0 section, so the base diff alone saw an Unreleased entry;
    the merge dropped it under the released heading and the next release refused.
    Against the tag only the late entry is named, not the ones v1.2.3 shipped.
    """
    t = FakeTools()
    t.base_log = "# Changelog\n\n## [Unreleased]\n\n- shipped\n"
    t.tag_log = RELEASED
    rc, out = frozen("pull_request", t, MOVED, ref="refs/pull/1/merge")
    assert rc == 1 and gated(t), out
    assert (
        "this pull request adds to ## [1.2.3], which v1.2.3 released, and a released "
        "section is frozen: - moved by a rebase (#979). Move it to ## [Unreleased]."
    ) in out, out
    fetch = ["git", "fetch", "-q", "--no-tags", "--depth=1", "origin", "refs/tags/v1.2.3"]
    assert fetch in t.argvs and ["git", "show", f"{DEFAULT_TIP}:CHANGELOG.md"] in t.argvs


def test_a_pull_request_on_a_base_that_already_broke_the_rule_is_refused() -> None:
    """a2254: #1005 landed under 6.36.0; every pull request after it diffed clean."""
    t = FakeTools()
    t.base_log = MOVED
    t.tag_log = RELEASED
    rc, out = frozen("pull_request", t, MOVED, ref="refs/pull/1/merge")
    assert rc == 1 and gated(t), out
    assert "adds to ## [1.2.3]" in out and "- moved by a rebase (#979)" in out, out
    assert "Move it to ## [Unreleased]." in out, out


def test_a_pull_request_with_no_base_is_still_refused_against_the_tag() -> None:
    """With no base to diff, the tag alone finds the entry and diffs nothing else."""
    t = FakeTools()
    t.base_log = MOVED  # `ls-tree` answers that a commit holds CHANGELOG.md
    t.tag_log = RELEASED
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "CHANGELOG.md").write_text(MOVED)
        found = check.pr_refrozen(t, {}, Path(tmp), None)
    assert found == {"1.2.3": ["- moved by a rebase (#979)"]}, found
    assert ["git", "show", f"{DEFAULT_TIP}:CHANGELOG.md"] in t.argvs
    assert not any(a[:2] == ["git", "show"] and a[2].startswith(BASE_SHA) for a in t.argvs)


def test_a_pull_request_with_no_changelog_fetches_no_tag() -> None:
    t = FakeTools()
    rc, _ = go("pull_request", t, ref="refs/pull/1/merge")
    assert rc == 0 and not any(a[-1].startswith("refs/tags/") for a in t.argvs)


def test_a_pull_request_may_add_to_unreleased_or_an_untagged_section() -> None:
    unreleased = RELEASED.replace("## [Unreleased]\n", "## [Unreleased]\n\n- new\n")
    release = RELEASED.replace("## [Unreleased]\n", "## [Unreleased]\n\n## [1.3.0]\n\n- new\n")
    reworded = RELEASED.replace("- shipped", "- shipped, spelt right")
    for log in (unreleased, release, reworded):
        t = FakeTools()
        rc, out = frozen("pull_request", t, log, ref="refs/pull/1/merge")
        assert rc == 0 and "::error" not in out, out


DRIFT = {
    "pyproject.toml": '[project]\nname = "demo"\nversion = "0"\n',
    "CHANGELOG.md": RELEASED,
}


def test_a_pull_request_whose_versions_disagree_is_refused() -> None:
    """A pyproject.toml at "0" beside a released CHANGELOG, and a stale __version__."""
    stale = {
        **DRIFT,
        "pyproject.toml": DRIFT["pyproject.toml"].replace('"0"', '"1.2.3"'),
        "src/demo/__init__.py": '__version__ = "1.2.2"\n',
    }
    for files, why in (
        (DRIFT, "pyproject.toml says '0', and CHANGELOG.md's newest release is 1.2.3"),
        (stale, "src/demo/__init__.py says __version__ '1.2.2', pyproject.toml says '1.2.3'"),
    ):
        t = FakeTools()
        t.tags = ""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc, _ = go("pull_request", t, files=files, ref="refs/pull/1/merge")
        assert rc == 1 and gated(t), out.getvalue()
        assert f"::error::version: {why}" in out.getvalue(), out.getvalue()


def test_a_stale_containerfile_label_fails_the_pull_request() -> None:
    """a2148: a Containerfile LABEL left behind fails where it is made, with the fix."""
    agreed = {**DRIFT, "pyproject.toml": DRIFT["pyproject.toml"].replace('"0"', '"1.2.3"')}
    stale = {**agreed, "Containerfile": 'FROM x\nLABEL version="1.2.2"\n'}
    t = FakeTools()
    t.tags = ""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc, _ = go("pull_request", t, files=stale, ref="refs/pull/1/merge")
    assert rc == 1 and gated(t), out.getvalue()
    assert (
        "::error::version: Containerfile labels the image 1.2.2, pyproject.toml says '1.2.3': "
        'add "Containerfile" to [tool.sdlc] version-files' in out.getvalue()
    ), out.getvalue()
    matching = {**agreed, "Containerfile": 'FROM x\nLABEL version="1.2.3"\n'}
    t = FakeTools()
    t.tags = ""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc, _ = go("pull_request", t, files=matching, ref="refs/pull/1/merge")
    assert rc == 0 and "::error::version" not in out.getvalue(), out.getvalue()
    unplain = {**agreed, "Containerfile\n::warning::x": 'LABEL version="1.2.3"\n'}
    t = FakeTools()
    t.tags = ""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc, _ = go("pull_request", t, files=unplain, ref="refs/pull/1/merge")
    assert rc == 1, out.getvalue()
    assert "::error::version: the Containerfile 'Containerfile\\n::warning::x' has a name" in (
        out.getvalue()
    ), out.getvalue()
    assert "\n::warning::" not in out.getvalue(), out.getvalue()


def test_versions_are_a_pull_request_question() -> None:
    agreed = {**DRIFT, "pyproject.toml": DRIFT["pyproject.toml"].replace('"0"', '"1.2.3"')}
    t = FakeTools()
    t.tags = ""
    rc, _ = go("pull_request", t, files=agreed, ref="refs/pull/1/merge")
    assert rc == 0
    t = FakeTools()
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc, _ = go("push", t, files=DRIFT, ref="refs/heads/topic")
    assert rc == 0 and "::error::version" not in out.getvalue()


SHIPPED_BOOTSTRAP = (Path(__file__).resolve().parent.parent / "bin" / "sdlc-bootstrap").read_text()


def test_a_stale_bootstrap_copy_fails_check_with_the_fix() -> None:
    """a2131: a .sdlc/bin/sdlc older than the shipped bootstrap turns the check red."""
    old = {".sdlc/bin/sdlc": SHIPPED_BOOTSTRAP.replace("cosign 3.1.6", "cosign 3.1.5")}
    for event_name, ref in (("pull_request", "refs/pull/1/merge"), ("push", "refs/heads/topic")):
        t = FakeTools()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc, _ = go(event_name, t, files=old, ref=ref)
        assert rc == 1 and gated(t), out.getvalue()
        assert "::error::bootstrap: .sdlc/bin/sdlc is not the bootstrap" in out.getvalue()
        assert "/usr/share/sdlc/bootstrap > .sdlc/bin/sdlc" in out.getvalue()


def test_the_shipped_bootstrap_or_none_passes() -> None:
    for files in ({".sdlc/bin/sdlc": SHIPPED_BOOTSTRAP}, {}):
        t = FakeTools()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc, _ = go("pull_request", t, files=files, ref="refs/pull/1/merge")
        assert rc == 0 and "::error::bootstrap" not in out.getvalue()


def test_a_bootstrap_copy_with_none_shipped_cannot_be_judged() -> None:
    files = {".sdlc/bin/sdlc": SHIPPED_BOOTSTRAP}
    with mock.patch.object(_bootstrap, "SHIPPED", (Path(tempfile.gettempdir()) / "none",)):
        why = refusal("pull_request", FakeTools(), files=files, ref="refs/pull/1/merge")
    assert "ships no bootstrap" in why


def test_a_pull_request_with_no_base_changelog_or_no_tag_is_not_compared() -> None:
    t = FakeTools()
    t.base_log = ""
    t.tags = ""
    rc, _ = frozen("pull_request", t, MOVED, ref="refs/pull/1/merge")
    assert rc == 0 and not any(a[:2] == ["git", "ls-tree"] for a in t.argvs)
    t = FakeTools()
    with contextlib.redirect_stdout(io.StringIO()):
        rc, _ = go("pull_request", t, files={"CHANGELOG.md": MOVED}, ref="refs/pull/1/merge")
    assert rc == 0 and not any(a[:2] == ["git", "show"] for a in t.argvs)


def test_a_default_push_that_lands_in_a_released_section_turns_main_red() -> None:
    """a2254: trentina's #1010 passed its check before v6.37.0 and merged after it.

    Its pull request's check never saw the merged tree, so the push asks, gated by
    that pull request or not, and main is red at once instead of at the next release.
    """
    for t in (merged("c" * 40), FakeTools()):
        rc, out = frozen("push", t, MOVED)
        assert rc == 1, out
        assert "the default branch since v1.2.3 adds to ## [1.2.3]" in out, out
        assert "- moved by a rebase (#979). Move it to ## [Unreleased]." in out, out
        assert "check: FAILED: changelog" in out, out
        fetch = ["git", "fetch", "-q", "--no-tags", "--depth=1", "origin", "refs/tags/v1.2.3"]
        assert fetch in t.argvs and ["git", "show", f"{DEFAULT_TIP}:CHANGELOG.md"] in t.argvs
        assert gated(t) != bool(t.trees), "a push its pull request gated runs no gates"


def test_a_default_push_in_order_or_a_topic_push_is_not_refused() -> None:
    t = merged("c" * 40)
    rc, out = frozen("push", t, RELEASED)
    assert rc == 0 and not gated(t) and "::error" not in out, out
    t = FakeTools()
    rc, out = frozen("push", t, MOVED, ref="refs/heads/topic")
    assert rc == 0 and not any(a[-1].startswith("refs/tags/") for a in t.argvs), out
    t = merged("c" * 40)
    rc, _ = go("push", t)
    assert rc == 0 and not any(a[:2] == ["git", "ls-remote"] for a in t.argvs)


def test_a_version_dispatch_refuses_an_entry_added_to_a_released_section() -> None:
    """a2017: the release would ship an entry its section says shipped in v1.2.3."""
    t = FakeTools()
    t.inputs = {"version": "1.3.0"}
    rc, out = frozen("workflow_dispatch", t, MOVED)
    assert rc == 1 and not t.launched, out
    assert "the default branch since v1.2.3 adds to ## [1.2.3]" in out, out
    fetch = ["git", "fetch", "-q", "--no-tags", "--depth=1", "origin", "refs/tags/v1.2.3"]
    assert fetch in t.argvs and ["git", "show", f"{DEFAULT_TIP}:CHANGELOG.md"] in t.argvs
    assert not any("/git/ref/heads/" in c[1] for c in t.calls)


def test_a_version_dispatch_compares_with_the_newest_tag() -> None:
    t = FakeTools()
    t.inputs = {"version": "1.2.3"}
    t.tags = f"{SHA}\trefs/tags/v1.2.3\n{SHA}\trefs/tags/v1.10.0^{{}}\n{SHA}\trefs/tags/vX\n"
    rc, out = frozen("workflow_dispatch", t, RELEASED)
    assert rc == 0 and gated(t), out
    assert any(a[-1] == "refs/tags/v1.10.0" for a in t.argvs if a[:2] == ["git", "fetch"])


def launched(t: FakeTools) -> list[str]:
    return [c for c, _ in t.launched]


def test_a_fleet_pull_request_runs_gourmand_after_the_gates() -> None:
    """#177: the cutover deleted every gourmand.yml and `sdlc ci` leaves Gourmand out."""
    t = FakeTools()
    rc, _ = go("pull_request", t, ref="refs/pull/1/merge")
    assert rc == 0 and launched(t) == ["ci", check.REVIEW]
    _, child = t.launched[1]
    assert child["SDLC_HOST_REPO"].startswith("/host/tmp/")  # the same launcher, nested


def test_gourmand_runs_wherever_the_gates_run() -> None:
    for name, ref in (
        ("push", "refs/heads/main"),
        ("push", "refs/heads/topic"),
        ("workflow_dispatch", "refs/heads/main"),
    ):
        t = FakeTools()
        go(name, t, ref=ref)
        scan = ["sarif"] if ref == "refs/heads/main" and name == "push" else []
        assert launched(t) == ["ci", check.REVIEW, *scan], (name, ref)


def test_no_gates_no_gourmand() -> None:
    t = merged("c" * 40)  # a push of the tree its pull request passed
    go("push", t, files=IMAGE)
    assert check.REVIEW not in launched(t)
    t = FakeTools()
    go("schedule", t, cron=check.POLL, files=IMAGE)
    assert check.REVIEW not in launched(t)


def test_gourmand_verdict_joins_the_gates() -> None:
    for gate_rc, review_rc, want in ((0, 1, 1), (1, 0, 1), (0, 2, 2), (0, 3, 2), (1, 2, 2)):
        t = FakeTools(gate_rc=gate_rc)
        t.review_rc = review_rc
        rc, _ = go("pull_request", t, ref="refs/pull/1/merge")
        assert rc == want, (gate_rc, review_rc)
        assert launched(t) == ["ci", check.REVIEW]  # a failed gate still gets reviewed


def test_a_failed_check_ends_with_what_failed() -> None:
    """a2175: the gates' summary is far above the end once Gourmand has printed."""
    t = FakeTools(gate_rc=1)
    t.review_rc = 2
    t.kept = {
        "ci": "\nsdlc: ---- ci: what failed ----\n  | CVE-0000-1\nsdlc: ci FAILED: container-scan\n"
    }
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc, _ = go("pull_request", t, ref="refs/pull/1/merge")
    tail = out.getvalue().splitlines()[-5:]
    assert rc == 2
    assert tail == [
        "sdlc: ---- ci: what failed ----",
        "  | CVE-0000-1",
        "sdlc: ci FAILED: container-scan",
        "sdlc gourmand failed before it could say which check",
        "check: FAILED: sdlc ci, sdlc gourmand",
    ], tail


def test_the_kept_summary_is_found_in_a_linked_worktree() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "wt"
        root.mkdir()
        assert check.git_dir(root) == root / ".git"
        (root / ".git").write_text(f"gitdir: {tmp}/main/.git/worktrees/wt\n")
        assert check.git_dir(root) == Path(tmp) / "main" / ".git" / "worktrees" / "wt"
        (root / ".git").write_text("gitdir: ../main/.git/worktrees/wt\n")
        assert check.git_dir(root) == root / "../main/.git/worktrees/wt"


def test_a_passing_check_prints_no_failed_summary() -> None:
    t = FakeTools()
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc, _ = go("pull_request", t, ref="refs/pull/1/merge")
    assert rc == 0 and "what failed" not in out.getvalue()


def test_a_repo_that_skips_gourmand_on_push_is_not_reviewed() -> None:
    skip = {"pyproject.toml": '[tool.sdlc.push]\nskip = ["gourmand", "semgrep"]\n'}
    t = FakeTools()
    rc, _ = go("pull_request", t, files=skip, ref="refs/pull/1/merge")
    assert rc == 0 and launched(t) == ["ci"]
    other = {"pyproject.toml": '[tool.sdlc.push]\nskip = ["semgrep"]\n'}
    t = FakeTools()
    go("pull_request", t, files=other, ref="refs/pull/1/merge")
    assert launched(t) == ["ci", check.REVIEW]


def sent_categories(tools: FakeTools) -> list[str]:
    """The category each upload carries, in upload order."""
    out = []
    for _, _, payload in uploads(tools):
        body = json.loads(payload or b"")
        assert body["commit_sha"] == SHA and body["ref"] == "refs/heads/main"
        doc = json.loads(gzip.decompress(base64.b64decode(body["sarif"])))
        out += [r["automationDetails"]["id"] for r in doc["runs"]]
    return out


def scanned(tools: FakeTools) -> bool:
    return gated(tools, "sarif")


def test_sarif_on_default_push_after_the_gates() -> None:
    t = FakeTools()
    t.sarif = SARIF
    rc, _ = go("push", t)
    assert rc == 0 and gated(t) and scanned(t)
    assert launched(t) == ["ci", check.REVIEW, "sarif"]
    assert sent_categories(t) == ["/language:python/", "semgrep/"]


def test_no_scan_off_the_default_branch() -> None:
    for name, ref in (("pull_request", "refs/pull/1/merge"), ("push", "refs/heads/topic")):
        t = FakeTools()
        t.sarif = SARIF
        go(name, t, ref=ref)
        assert not scanned(t) and not uploads(t), name


def test_only_the_scan_gets_the_sarif_mount() -> None:
    """`sdlc ci` runs the repo's code; only `sdlc sarif`, which runs none, may write the upload."""
    t = FakeTools()
    go("push", t)
    mounts = {command: child.get("SDLC_HOST_SARIF") for command, child in t.launched}
    assert mounts["ci"] is None
    assert mounts["sarif"].startswith("/host/tmp/") and mounts["sarif"].endswith(check.SARIF_DIR)


def test_a_push_its_pr_gated_still_scans_and_its_findings_do_not_fail_it() -> None:
    t = merged("c" * 40)
    t.sarif, t.sarif_rc = SARIF, 1
    rc, _ = go("push", t)
    assert rc == 0 and not gated(t) and scanned(t)
    assert sent_categories(t) == ["/language:python/", "semgrep/"]


def test_a_scan_that_could_not_run_is_an_error_annotation_on_a_push() -> None:
    """The gates already judged the tree: a broken scan is reported, not a held release."""
    for t in (merged("c" * 40), FakeTools()):
        t.sarif_rc = 3
        rc, out = printed("push", t)
        assert rc == check.CLEAN and scanned(t)
        assert "::error::the code-scanning scan did not complete" in out


def test_a_push_whose_gates_found_still_fails_whatever_the_scan() -> None:
    t = FakeTools(gate_rc=1)
    t.sarif_rc = 3
    assert printed("push", t)[0] == check.FOUND


def test_weekly_scans_and_its_verdict_is_the_scan() -> None:
    for scan_rc, want in ((0, 0), (1, 1), (3, 2)):
        t = FakeTools()
        t.sarif, t.sarif_rc = SARIF, scan_rc
        rc, _ = go("schedule", t, files=PYPI, cron=check.WEEKLY)
        assert rc == want and scanned(t) and not gated(t), scan_rc
        assert sent_categories(t) == ["/language:python/", "semgrep/"]


def test_the_parent_poll_does_not_scan() -> None:
    t = FakeTools()
    go("schedule", t, files=IMAGE, cron=check.POLL)
    assert not scanned(t) and not uploads(t)


def test_nothing_written_is_nothing_uploaded() -> None:
    t = FakeTools()
    go("push", t)
    assert scanned(t) and not uploads(t)


def test_a_file_from_an_earlier_run_is_not_uploaded() -> None:
    t = FakeTools()
    with tempfile.TemporaryDirectory() as tmp:
        stale = Path(tmp) / check.SARIF_DIR
        stale.mkdir()
        (stale / "codeql-results.sarif").write_text('{"runs": [{}]}')
        t.env = {"RUNNER_TEMP": tmp}
        go("push", t)
    assert scanned(t) and not uploads(t)


def printed(event_name: str, tools: FakeTools, **kwargs: Any) -> tuple[int, str]:
    """`go`, with what the job printed."""
    with contextlib.redirect_stdout(io.StringIO()) as out:
        rc, _ = go(event_name, tools, **kwargs)
    return rc, out.getvalue()


def test_a_refused_upload_is_a_warning_not_a_failure() -> None:
    t = FakeTools()
    t.sarif, t.upload_status = SARIF, 403
    rc, out = printed("push", t)
    assert rc == 0 and len(uploads(t)) == len(SARIF)
    assert "::warning::uploading codeql-results.sarif answered 403" in out


def weekly_printed(tools: FakeTools) -> tuple[int, str]:
    """The weekly run, with what the job printed."""
    with contextlib.redirect_stdout(io.StringIO()) as out:
        rc, _ = go("schedule", tools, files=PYPI, cron=check.WEEKLY)
    return rc, out.getvalue()


def test_a_refused_upload_fails_the_weekly_run() -> None:
    """The weekly scan is the verdict, and a scan nobody received did not report."""
    for status in (403, 422, 500):
        t = FakeTools()
        t.sarif, t.upload_status = SARIF, status
        rc, out = weekly_printed(t)
        assert rc == check.CANNOT_RUN and len(uploads(t)) == len(SARIF), status
        assert f"::error::uploading codeql-results.sarif answered {status}" in out


def test_code_scanning_not_offered_is_not_a_weekly_failure() -> None:
    """A private repo without Advanced Security has nowhere to send it; nothing to fix."""
    for said in (
        b'{"message": "Advanced Security must be enabled for this repository to use code '
        b'scanning."}',
        b'{"message": "Code Security must be enabled for this repository to use code scanning."}',
    ):
        t = FakeTools()
        t.sarif, t.upload_status, t.upload_body = SARIF, 403, said
        rc, out = weekly_printed(t)
        assert rc == check.CLEAN and "::warning::code scanning is not offered here" in out
        assert "::error::" not in out


def test_unreadable_sarif_fails_the_weekly_run() -> None:
    t = FakeTools()
    t.sarif = {"codeql-results.sarif": "not json", "semgrep.sarif": '{"runs": [{}]}'}
    rc, out = weekly_printed(t)
    assert rc == check.CANNOT_RUN and sent_categories(t) == ["semgrep/"]
    assert "::error::codeql-results.sarif is not readable SARIF" in out


def test_sarif_without_a_list_of_run_objects_fails_the_weekly_run() -> None:
    for shape in ("[]", '{"runs": {}}', '{"runs": [1]}', '{"runs": [{}, "x"]}'):
        t = FakeTools()
        t.sarif = {"codeql-results.sarif": shape, "semgrep.sarif": '{"runs": [{}]}'}
        rc, out = weekly_printed(t)
        assert rc == check.CANNOT_RUN and sent_categories(t) == ["semgrep/"], shape
        assert "::error::codeql-results.sarif has no SARIF runs, not uploaded" in out, shape


def test_a_planned_check_with_no_sarif_fails_the_weekly_run() -> None:
    for scan_rc in (0, 1):
        t = FakeTools()
        t.sarif, t.sarif_rc = {"semgrep.sarif": '{"runs": [{}]}'}, scan_rc
        t.planned = ["codeql", "semgrep"]
        rc, out = weekly_printed(t)
        assert rc == check.CANNOT_RUN and sent_categories(t) == ["semgrep/"], scan_rc
        assert "::error::codeql ran under sdlc sarif and wrote no codeql-results.sarif" in out


def test_a_planned_check_with_no_sarif_is_an_error_annotation_on_a_push() -> None:
    t = FakeTools()
    t.sarif, t.planned = {}, ["codeql"]
    rc, out = printed("push", t)
    assert rc == check.CLEAN
    assert "::error::codeql ran under sdlc sarif and wrote no codeql-results.sarif" in out
    assert "::error::the code-scanning scan did not complete" in out


def test_no_list_of_what_was_planned_fails_the_weekly_run() -> None:
    t = FakeTools()
    t.sarif, t.planned = SARIF, ["-"]
    rc, out = weekly_printed(t)
    assert rc == check.CANNOT_RUN and "::error::sdlc sarif wrote no list" in out


def test_a_scan_that_could_not_run_is_not_asked_for_its_files() -> None:
    t = FakeTools()
    t.sarif_rc, t.planned = 3, ["codeql"]
    rc, out = weekly_printed(t)
    assert rc == check.CANNOT_RUN and "wrote no codeql-results.sarif" not in out


def test_unreadable_or_runless_sarif_is_skipped_and_the_rest_sent() -> None:
    for bad in ("not json", '{"runs": "x"}', "[]"):
        t = FakeTools()
        t.sarif = {"codeql-results.sarif": bad, "semgrep.sarif": '{"runs": [{}]}'}
        rc, out = printed("push", t)
        assert rc == 0 and sent_categories(t) == ["semgrep/"], bad
        assert "::warning::codeql-results.sarif" in out, bad


def test_an_oversized_sarif_is_not_sent() -> None:
    t = FakeTools()
    t.sarif = SARIF
    limit, check.SARIF_LIMIT = check.SARIF_LIMIT, 10
    try:
        rc, out = printed("push", t)
    finally:
        check.SARIF_LIMIT = limit
    assert rc == 0 and not uploads(t) and "over GitHub's limit" in out


def test_launcher_is_pinned_and_mounts_the_host_path() -> None:
    t = FakeTools()
    go("pull_request", t)
    assert [check.SDLC, "launcher", SDLC_REF] in t.argvs
    command, child = t.launched[0]
    assert command == "ci"
    assert child["SDLC_HOST_REPO"].startswith("/host/tmp/")
    assert child["CONTAINER_HOST"] == "unix:///var/run/docker.sock"


def test_launcher_refuses_an_unpinned_image() -> None:
    t = FakeTools()
    t.image = "quay.io/crunchtools/sdlc:1"
    msg = ""
    try:
        go("pull_request", t)
    except CannotRunError as exc:
        msg = str(exc)
    assert "pinned" in msg, "an unpinned image ran the gates"


def test_fetch_tree_checks_out_the_event_commit() -> None:
    t = FakeTools()
    go("pull_request", t)
    gits = [a for a in t.argvs if a[0] == "git"]
    assert gits[0] == ["git", "init", "-q", "."], gits
    assert gits[1] == ["git", "remote", "add", "origin", f"https://github.com/{REPO}"], gits
    assert gits[2] == ["git", "fetch", "-q", "--depth=1", "origin", SHA], gits
    assert gits[3] == ["git", "checkout", "-q", "FETCH_HEAD"], gits


def test_fetch_tree_leaves_an_existing_tree() -> None:
    t = FakeTools()
    go("pull_request", t, files={".git/HEAD": "ref: refs/heads/main\n"})
    # The secret scan's base fetch (--no-tags) and the CHANGELOG reads are not fetch_tree's.
    tree = ("init", "remote", "fetch", "checkout")
    assert not [a for a in t.argvs if a[:1] == ["git"] and a[1] in tree and "--no-tags" not in a], (
        "fetched over an existing tree"
    )


def test_fetch_tree_needs_the_commit() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        msg = ""
        try:
            check.fetch_tree(FakeTools(), {}, Path(tmp), REPO)
        except CannotRunError as exc:
            msg = str(exc)
    assert "GITHUB_SHA" in msg, "fetched with no commit named"


def test_launcher_cache_without_runner_temp_is_unmapped() -> None:
    t = FakeTools()
    t.env = {"RUNNER_TEMP": ""}
    go("pull_request", t)
    _command, child = t.launched[0]
    assert "SDLC_HOST_CACHE" not in child, "a cache mapped without RUNNER_TEMP"


def test_launcher_cache_is_named_by_its_host_path() -> None:
    t = FakeTools()
    with tempfile.TemporaryDirectory() as tmp:
        t.env["RUNNER_TEMP"] = tmp
        go("pull_request", t)
    _command, child = t.launched[0]
    assert child["XDG_CACHE_HOME"].endswith("/sdlc-cache"), child
    assert child["SDLC_HOST_CACHE"].startswith("/host/tmp/"), child
    assert child["SDLC_HOST_CACHE"].endswith("/sdlc-cache"), child


# ------------------------------------------------------------------ publish, many images

_core.EXTRA_IMAGES[REPO] = ("demo-base",)  # what sdlc would review
OPT_OUT = {**IMAGE, "pyproject.toml": "[tool.sdlc.image]\npublish = false\n"}
MANY = {
    **IMAGE,
    "Containerfile.base": "FROM quay.io/ubi/ubi10-minimal:latest\n",
    "pyproject.toml": (
        '[[tool.sdlc.images]]\nname = "demo-base"\ncontainerfile = "Containerfile.base"\n'
    ),
}


def test_trentina_may_publish_its_l2_model() -> None:
    """EXTRA_IMAGES gives crunchtools/trentina its L2 model image (a1793), and no other repo."""
    entry = (
        '[[tool.sdlc.images]]\nname = "trentina-l2-model"\ncontainerfile = "m/Containerfile"\n'
        'context = "m"\nboot = "none"\nboot-none-reason = "data only"\n'
    )
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "m").mkdir()
        (root / "m" / "Containerfile").write_text("FROM scratch\n")
        (root / "pyproject.toml").write_text("[tool.sdlc.image]\npublish = false\n" + entry)
        found = _core.images(root, "crunchtools/trentina")
        assert [i.name for i in found] == ["trentina-l2-model"], found
        msg = ""
        try:
            _core.images(root, "crunchtools/rotv")
        except CannotRunError as exc:
            msg = str(exc)
        assert "may publish only" in msg, msg


def test_publish_false_plans_no_image() -> None:
    rc, plan = go("push", FakeTools(prs=[pr()]), files=OPT_OUT)
    assert rc == 0 and plan["image"] is False
    t = FakeTools()
    t.base = DIGEST_B
    assert go("schedule", t, files=OPT_OUT, cron=check.POLL)[1]["image"] is False
    assert not [a for a in t.argvs if a[0] == "skopeo"], "polled an image it does not publish"
    rc, plan = go("schedule", FakeTools(), files=OPT_OUT, cron=check.WEEKLY)
    assert plan["image"] is False


def test_publish_false_with_an_extra_image_still_plans_it() -> None:
    files = {
        **MANY,
        "pyproject.toml": "[tool.sdlc.image]\npublish = false\n" + MANY["pyproject.toml"],
    }
    assert go("push", FakeTools(prs=[pr()]), files=files)[1]["image"] is True


def test_many_images_poll_each_parent() -> None:
    t = FakeTools()
    rc, plan = go("schedule", t, files=MANY, cron=check.POLL)
    assert rc == 0 and plan["image"] is False
    published = [a[-1] for a in t.argvs if a[:2] == ["skopeo", "inspect"] and "--format" not in a]
    assert published == [
        "docker://quay.io/crunchtools/demo:latest",
        "docker://quay.io/crunchtools/demo-base:latest",
    ], published
    t = FakeTools()
    t.base = DIGEST_B
    assert go("schedule", t, files=MANY, cron=check.POLL)[1]["image"] is True


def test_plan_boot_is_true_only_when_an_image_sets_a_boot_job_key() -> None:
    def planned(body: str) -> object:
        files = {**IMAGE, "pyproject.toml": f"[tool.sdlc.image]\n{body}"}
        return go("push", FakeTools(), files=files)[1]["boot"]

    assert go("push", FakeTools(), files=IMAGE)[1]["boot"] is False
    assert go("push", FakeTools())[1]["boot"] is False
    assert planned('boot = "mcp"\n') is False
    assert planned("free-disk = false\n") is False
    assert planned('boot = "command"\nboot-command = "true"\n') is True
    assert planned('contract-test = "true"\n') is True
    assert planned("free-disk = true\n") is True
    extra = {**MANY, "pyproject.toml": MANY["pyproject.toml"] + 'contract-test = "true"\n'}
    assert go("push", FakeTools(), files=extra)[1]["boot"] is True


def test_poll_reads_the_parent_build_args_choose() -> None:
    text = "ARG B=reg/x:1\nFROM ${B}\n"
    assert _core.final_base(text, {"B": "quay.io/crunchtools/demo-base:latest"}) == (
        "quay.io/crunchtools/demo-base:latest"
    )


TAG_SHA = "7" * 40
APP = "ashigaru-crunchtools-com[bot]"
TAGGED = {
    **IMAGE,
    "pyproject.toml": '[project]\nname = "demo"\nversion = "1.2.3"\n',
    "CHANGELOG.md": "# Changelog\n\n## [Unreleased]\n\n## [1.2.3] - 2026-11-26\n\n- shipped\n",
}


class TagTools(FakeTools):
    """FakeTools whose API also knows a tag v1.2.3 and who made it."""

    def __init__(self, pusher: str = APP, role: str = "admin", **kw: Any) -> None:
        super().__init__(**kw)
        self.inputs = {"promote_tag": "v1.2.3"}
        self.pusher = pusher  # the activity log's actor; "" records no push
        self.role = role  # what the collaborator permission answers
        self.release_author = ""  # a GitHub Release's author; "" has no Release

    def rest(self, method: str, path: str) -> Response:
        def answer(doc: object) -> Response:
            return Response(200, json.dumps(doc).encode())

        if path == f"/repos/{REPO}/git/ref/tags/v1.2.3":
            return answer({"object": {"type": "commit", "sha": TAG_SHA}})
        if "/activity?" in path:
            pushes = [{"after": TAG_SHA, "actor": {"login": self.pusher}}] if self.pusher else []
            return answer(pushes)
        if path.endswith("/releases/tags/v1.2.3"):
            if not self.release_author:
                return Response(404, b"")
            return answer({"author": {"login": self.release_author}})
        if "/collaborators/" in path:
            return answer({"role_name": self.role})
        return super().rest(method, path)


def tagged(t: FakeTools, files: dict[str, str] | None = None, **kw: Any) -> tuple[int, dict, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc, plan = go("workflow_dispatch", t, files=TAGGED if files is None else files, **kw)
    return rc, plan, out.getvalue()


def test_a_promote_tag_dispatch_gates_the_tags_commit_and_plans_its_image() -> None:
    t = TagTools()
    rc, plan, _ = tagged(t)
    assert rc == 0 and gated(t)
    assert plan["image"] is True and plan["pages"] is False and plan["release"] is None
    assert plan["promote_tag"] == {"version": "1.2.3", "sha": TAG_SHA}, plan
    fetch = [a for a in t.argvs if a[:2] == ["git", "fetch"]]
    assert fetch and fetch[0][-1] == TAG_SHA, fetch  # the tag's commit, not the dispatch head
    assert all(SHA not in a for a in fetch), fetch


def test_a_promote_tag_dispatch_is_trusted_through_an_admin_release() -> None:
    t = TagTools(pusher="")
    t.release_author = "scott"
    rc, plan, _ = tagged(t)
    assert rc == 0 and plan["promote_tag"]["sha"] == TAG_SHA


def test_a_promote_tag_whose_changelog_is_not_the_version_is_refused() -> None:
    stale = {
        **TAGGED,
        "CHANGELOG.md": "# Changelog\n\n## [Unreleased]\n\n## [1.2.2] - 2026-11-01\n",
    }
    t = TagTools()
    rc, _, out = tagged(t, stale)
    assert rc == 1 and not t.launched
    assert "::error::promote_tag v1.2.3 refused:" in out, out
    assert "CHANGELOG.md's newest release is '1.2.2', not 1.2.3" in out, out


def test_a_promote_tag_whose_pyproject_version_differs_is_refused() -> None:
    other = {**TAGGED, "pyproject.toml": '[project]\nname = "demo"\nversion = "1.2.4"\n'}
    t = TagTools()
    rc, _, out = tagged(t, other)
    assert rc == 1 and not t.launched
    assert "pyproject.toml states '1.2.4', not 1.2.3" in out, out


def test_a_promote_tag_made_by_a_writer_is_refused() -> None:
    t = TagTools(pusher="dev", role="write")
    rc, _, out = tagged(t)
    assert rc == 1 and not t.launched
    assert "was made by dev, not the App or a maintainer" in out, out


def test_a_promote_tag_nothing_records_is_refused() -> None:
    t = TagTools(pusher="")
    rc, _, out = tagged(t)
    assert rc == 1 and not t.launched
    assert "nothing records who made v1.2.3" in out, out


def test_a_promote_tag_in_a_repo_with_no_image_is_refused() -> None:
    t = TagTools()
    files = {k: v for k, v in TAGGED.items() if k != "Containerfile"}
    rc, plan, out = tagged(t, files)
    assert rc == 1 and not t.launched and plan["image"] is False
    assert f"{REPO} publishes no image" in out, out


def test_a_promote_tag_with_a_version_is_two_dispatches_and_cannot_run() -> None:
    t = TagTools()
    t.inputs = {"promote_tag": "v1.2.3", "version": "1.2.3"}
    assert "two dispatches" in refusal("workflow_dispatch", t, files=TAGGED)
    assert not t.launched


def test_a_promote_tag_off_the_default_branch_cannot_run() -> None:
    t = TagTools()
    msg = refusal("workflow_dispatch", t, files=TAGGED, ref="refs/heads/topic")
    assert "runs the default branch's workflow" in msg, msg
    assert not t.launched


def test_a_release_dispatch_on_a_tree_its_pr_passed_runs_no_gates() -> None:
    """Phase 0 (docs/lifecycle.md): the release cut does not rerun what the PR judged."""
    t = merged("c" * 40)
    t.inputs = {"version": "1.2.3"}
    rc, plan = go("workflow_dispatch", t, files=IMAGE)
    assert rc == 0 and not gated(t) and not launched(t)
    assert plan["image"] is False and plan["release"] is None


def test_a_release_dispatch_gates_when_the_tree_or_the_check_differs() -> None:
    for t in (merged("d" * 40), merged("c" * 40, "failure"), FakeTools()):
        t.inputs = {"version": "1.2.3"}
        rc, _ = go("workflow_dispatch", t, files=IMAGE)
        assert rc == 0 and gated(t)


def test_only_a_default_branch_version_dispatch_reuses_the_pr() -> None:
    """A bare dispatch, or one off the default branch, asks for no evidence and gates."""
    t = merged("c" * 40)
    go("workflow_dispatch", t)
    assert gated(t) and not any("/pulls" in c[1] for c in t.calls)
    t = merged("c" * 40)
    t.inputs = {"version": "1.2.3"}
    go("workflow_dispatch", t, ref="refs/heads/topic")
    assert gated(t)


def test_a_release_dispatch_write_would_refuse_is_refused_before_any_reuse() -> None:
    t = merged("c" * 40)
    t.inputs = {"version": "not-semver"}
    rc, _ = go("workflow_dispatch", t)
    assert rc == 1 and not gated(t) and not any("/pulls" in c[1] for c in t.calls)


PARENT, HEAD = "1" * 40, "2" * 40
VERSION = "6.33.0"


def released(
    files: dict[str, str], *, extra: dict[str, str] | None = None, conclusion: str = "success"
) -> tuple[FakeTools, dict[str, str]]:
    """The App's release PR of VERSION on PARENT, whose files are `files`.

    HEAD's tree is `release_edits` over PARENT's, plus `extra`, which a release
    never writes. PARENT merged a pull request whose check concluded `conclusion`.
    Returns the fake and HEAD's files, the checkout's.
    """
    edits = _bump.release_edits(files.get, VERSION, RELEASE_DAY)
    head_files = {**files, **edits, **(extra or {})}
    p = pr(ref="fix/x")
    p["head"]["sha"] = "e" * 40
    t = FakeTools(prs=[p])
    t.jobs = [{"id": 90, "name": check.REQUIRED_CHECK, "conclusion": conclusion}]
    t.logs = {90: logged(tested_line("a" * 40, 7, "main"))}
    t.trees = {PARENT: "a" * 40, HEAD: "f" * 40, "e" * 40: "a" * 40}
    t.parents = {HEAD: [PARENT]}
    for tree, held in (("a" * 40, files), ("f" * 40, head_files)):
        t.listings[tree] = [
            {"path": k, "mode": "100644", "type": "blob", "sha": blob_sha(v)}
            for k, v in held.items()
        ]
        t.blobs |= {blob_sha(v): v for v in held.values()}
    t.head_ref, t.head_sha, t.pr_base = f"ashigaru/release-{VERSION}", HEAD, PARENT
    return t, head_files


def test_a_blob_id_is_gits() -> None:
    """`release_of` compares the API's blob ids with ones it computes, so they must be git's."""
    assert blob_sha("") == "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
    assert blob_sha("h\u00e9llo\n") == "5fb50d3c93474f139362304b663fe44e9d17a26e"


def test_the_apps_release_pr_of_a_gated_tree_runs_only_version_and_changelog() -> None:
    t, head = released(RELEASABLE)
    rc, out = printed("pull_request", t, files=head, ref="refs/pull/1/merge")
    assert rc == 0 and not launched(t), out
    assert f"the release of {VERSION} on {PARENT}; only version and changelog" in out
    assert not any("/pulls/1/files" in c[1] for c in t.calls), "it asked for the image gates"


def test_the_release_pr_still_answers_the_version_and_changelog_checks() -> None:
    t, head = released(RELEASABLE)
    drifted = {**head, "pyproject.toml": '[project]\nname = "demo"\nversion = "6.32.0"\n'}
    rc, out = printed("pull_request", t, files=drifted, ref="refs/pull/1/merge")
    assert rc == 1 and not launched(t) and "check: FAILED: version" in out, out
    t, head = released(RELEASABLE)
    t.tags, t.base_log = f"{SHA}\trefs/tags/v6.32.0\n", RELEASABLE["CHANGELOG.md"]
    moved = head["CHANGELOG.md"] + "\n- slipped in\n"  # under 6.32.0, which v6.32.0 released
    rc, out = printed(
        "pull_request", t, files={**head, "CHANGELOG.md": moved}, ref="refs/pull/1/merge"
    )
    assert rc == 1 and not launched(t) and "check: FAILED: changelog" in out, out


def test_a_release_pr_that_is_not_exactly_the_release_gates() -> None:
    """One byte past the release's edits, an ungated parent or a moved base: every gate runs."""
    t, head = released(RELEASABLE, extra={"src/x.py": "print('hi')\n"})
    rc, out = printed("pull_request", t, files=head, ref="refs/pull/1/merge")
    assert rc == 0 and launched(t) == ["ci", check.REVIEW], out
    assert f"is not exactly the release of {VERSION}" in out
    t, head = released(RELEASABLE, conclusion="failure")
    go("pull_request", t, files=head, ref="refs/pull/1/merge")
    assert launched(t) == ["ci", check.REVIEW]
    t, head = released(RELEASABLE)
    t.pr_base = BASE_SHA
    rc, out = printed("pull_request", t, files=head, ref="refs/pull/1/merge")
    assert launched(t) == ["ci", check.REVIEW] and "the base moved past" in out
    t, head = released(RELEASABLE)
    t.parents = {HEAD: [PARENT, "9" * 40]}
    go("pull_request", t, files=head, ref="refs/pull/1/merge")
    assert launched(t) == ["ci", check.REVIEW]


def test_only_a_release_branch_of_this_repo_is_asked() -> None:
    for ref, repo in (("fix/a1-x", REPO), (f"ashigaru/release-{VERSION}", "fork/demo")):
        t, head = released(RELEASABLE)
        t.head_ref, t.head_repo = ref, repo
        go("pull_request", t, files=head, ref="refs/pull/1/merge")
        assert launched(t) == ["ci", check.REVIEW]
        assert not any("/git/" in c[1] for c in t.calls), "it read trees it had no cause to"


def test_a_pull_requests_check_records_the_tree_it_checked_out() -> None:
    """The merge with the base as it stood, read back by `gated_on_pr`; printed once."""
    t = FakeTools()
    rc, out = printed("pull_request", t, ref="refs/pull/1/merge")
    assert rc == 0, out
    assert out.splitlines().count(tested_line("7" * 40, 1, "main")) == 1, out
    assert ["git", "rev-parse", "HEAD^{tree}"] in t.argvs


def push_and_dispatch(t: Callable[[], FakeTools]) -> list[FakeTools]:
    """The two runs `gated_on_pr` may spare, each on a fresh fake from `t`."""
    push = t()
    go("push", push, files=IMAGE)
    dispatch = t()
    dispatch.inputs = {"version": "1.2.3"}
    go("workflow_dispatch", dispatch, files=IMAGE)
    return [push, dispatch]


def test_a_retargeted_pull_request_gates() -> None:
    """Opened on `dev`, tested as head+dev, retargeted to main and merged unretested.

    The head's tree is the merged tree; the tree the check tested is not, and the
    record names `dev`, not the base the pull request merged into.
    """
    for t in push_and_dispatch(lambda: merged("d" * 40, base="dev")):
        assert gated(t)
    for t in push_and_dispatch(lambda: merged("c" * 40, base="dev")):
        assert gated(t)


def test_a_pull_request_tested_over_a_commit_later_reverted_gates() -> None:
    """Tested as head+X while main held X; X reverted, the merge is the head's tree alone."""
    for t in push_and_dispatch(lambda: merged("9" * 40)):
        assert gated(t), "the gates never saw the head's own tree"


def test_a_pass_on_another_pull_request_of_the_same_head_is_no_evidence() -> None:
    for t in push_and_dispatch(lambda: merged("c" * 40, number=8)):
        assert gated(t)


def test_an_older_pass_behind_a_newer_failure_is_no_evidence() -> None:
    def shadowed() -> FakeTools:
        t = merged("c" * 40)
        t.runs = [{"id": 9}, {"id": 10}]
        t.run_jobs = {10: [{"id": 100, "name": check.REQUIRED_CHECK, "conclusion": "failure"}]}
        return t

    for t in push_and_dispatch(shadowed):
        assert gated(t)
        assert not any(c[1].endswith("/actions/jobs/90/logs") for c in t.calls)


def test_a_check_with_no_single_record_is_no_evidence() -> None:
    """A run from before the record, a log GitHub let expire, would not show or cannot find,
    or a second line repo code printed."""
    for log in (
        410,
        403,
        404,
        logged("== gates", "ok"),
        logged(*[tested_line("c" * 40, 7, "main")] * 2),
    ):

        def fake(log: str | int = log) -> FakeTools:
            t = merged("c" * 40)
            t.logs = {90: log}
            return t

        for t in push_and_dispatch(fake):
            assert gated(t), log
    t = merged("c" * 40)
    t.logs = {90: f"echo {tested_line('c' * 40, 7, 'main')}\n"}  # not where the job wrote it
    go("push", t, files=IMAGE)
    assert gated(t)


def test_a_release_pr_whose_tree_github_truncated_gates() -> None:
    """A listing GitHub cut short cannot be compared, whichever side it is."""
    for tree in ("a" * 40, "f" * 40):
        t, head = released(RELEASABLE)
        t.truncated = {tree}
        rc, out = printed("pull_request", t, files=head, ref="refs/pull/1/merge")
        assert rc == 0 and launched(t) == ["ci", check.REVIEW] and "truncated a tree" in out, out


def test_a_release_pr_whose_files_cannot_be_read_gates() -> None:
    """A CHANGELOG that is no regular file, or a blob not whole, UTF-8 base64, is no release."""
    log = blob_sha(RELEASABLE["CHANGELOG.md"])
    for answer in (
        {"content": "x", "encoding": "utf-8"},
        {"content": "not base64!", "encoding": "base64"},
        {"content": base64.b64encode(b"\xff\xfe").decode(), "encoding": "base64"},
    ):
        t, head = released(RELEASABLE)
        t.blob_answers = {log: answer}
        rc, out = printed("pull_request", t, files=head, ref="refs/pull/1/merge")
        assert rc == 0 and launched(t) == ["ci", check.REVIEW], (answer, out)
        assert "has no release of" in out, (answer, out)
    t, head = released(RELEASABLE)
    for entry in t.listings["a" * 40]:
        if entry["path"] == "CHANGELOG.md":
            entry["mode"] = "120000"  # a symlink: release_edits may not read it
    rc, out = printed("pull_request", t, files=head, ref="refs/pull/1/merge")
    assert rc == 0 and launched(t) == ["ci", check.REVIEW] and "has no release of" in out, out


def test_launcher_trusts_the_mounted_workspace() -> None:
    """bin/sdlc runs git in the runner's workspace, owned by another uid (#157)."""
    t = FakeTools()
    t.env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.x", "GIT_CONFIG_VALUE_0": "y"}
    go("pull_request", t)
    _, child = t.launched[0]
    assert child["GIT_CONFIG_COUNT"] == "2"
    assert (child["GIT_CONFIG_KEY_0"], child["GIT_CONFIG_VALUE_0"]) == ("core.x", "y")
    assert child["GIT_CONFIG_KEY_1"] == "safe.directory"
    assert Path(child["GIT_CONFIG_VALUE_1"]).name == "ws"  # the workspace, never `*`


def test_fetch_tree_trusts_only_the_workspace_and_keeps_git_config() -> None:
    """fetch_tree's git calls name the workspace as safe.directory after the job's own
    GIT_CONFIG_* entries, which survive (#157)."""
    t = FakeTools()
    t.env = {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.x",
        "GIT_CONFIG_VALUE_0": "y",
        "GITHUB_TOKEN": "tok",
    }
    go("pull_request", t)
    fetched = [e for a, e in zip(t.argvs, t.envs, strict=True) if a[:1] == ["git"]]
    assert [a[:2] for a in t.argvs if a[:1] == ["git"] and "--no-tags" not in a] == [
        ["git", "init"],
        ["git", "remote"],
        ["git", "fetch"],
        ["git", "checkout"],  # no CHANGELOG.md here, so no release_tags (a2254)
        ["git", "rev-parse"],  # the tree the pull request's check tested (record_tested)
    ]
    for env in fetched:
        assert env["GIT_CONFIG_COUNT"] == "5"
        assert (env["GIT_CONFIG_KEY_0"], env["GIT_CONFIG_VALUE_0"]) == ("core.x", "y")
        assert env["GIT_CONFIG_KEY_1"] == "http.https://github.com/.extraheader"
        assert env["GIT_CONFIG_KEY_2"] == "maintenance.auto"
        assert env["GIT_CONFIG_KEY_4"] == "safe.directory"
        assert Path(env["GIT_CONFIG_VALUE_4"]).name == "ws"  # the workspace, never `*`


def shallow_fetches(src: Path, into: Path, env: Mapping[str, str]) -> list[list[str]]:
    """check's three depth-1 fetches into one clone, real git: the argvs git started."""
    trace = into.parent / f"{into.name}.trace"
    genv = {**env, "GIT_TRACE2_EVENT": str(trace)}
    head, base = (
        subprocess.run(
            ["git", "rev-parse", r], cwd=src, capture_output=True, text=True, check=True
        ).stdout.strip()
        for r in ("HEAD", "HEAD~1")
    )
    into.mkdir()
    for argv in (
        ["git", "init", "-q", "."],
        ["git", "remote", "add", "origin", src.as_uri()],
        ["git", "fetch", "-q", "--depth=1", "origin", head],  # fetch_tree
        ["git", "checkout", "-q", "FETCH_HEAD"],
        ["git", "fetch", "-q", "--no-tags", "--depth=1", "origin", base],  # diff_base
        ["git", "fetch", "-q", "--no-tags", "--depth=1", "origin", "refs/tags/v1.0.0"],
    ):
        subprocess.run(argv, cwd=into, env=genv, check=True, capture_output=True)
    events = [json.loads(line) for line in trace.read_text().splitlines()]
    return [e["argv"][1:] for e in events if e.get("event") == "start"]


def test_fetches_start_no_maintenance_to_race_the_next() -> None:
    """Each fetch detaches `git maintenance run --auto`, which repacks the shallow clone
    while check's next fetch writes it: "shallow file has changed since we read it",
    exit 2 (a2333). git_env turns it off; without it, git starts one per fetch."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        src = root / "src"
        src.mkdir()
        bare = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": tmp,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run([*git, "init", "-q", "."], cwd=src, env=bare, check=True)
        git_config = ["git", "config", "uploadpack.allowAnySHA1InWant", "true"]
        subprocess.run(git_config, cwd=src, env=bare, check=True)
        for c in range(3):
            for i in range(120):  # past fetch.unpackLimit, so each fetch keeps a pack
                (src / f"f{i}").write_text(f"{c} {i}\n")
            subprocess.run([*git, "add", "-A"], cwd=src, env=bare, check=True)
            subprocess.run([*git, "commit", "-qm", f"c{c}"], cwd=src, env=bare, check=True)
            if c == 1:
                subprocess.run([*git, "tag", "v1.0.0"], cwd=src, env=bare, check=True)

        def maintained(argvs: list[list[str]]) -> int:
            return sum(a[:2] == ["maintenance", "run"] for a in argvs)

        # The plain clone's maintenance still starts, but in the foreground: detached, its
        # repack races this test's own next fetch, exit 128 (a2621).
        plain = {
            **bare,
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "maintenance.autoDetach",
            "GIT_CONFIG_VALUE_0": "false",
            "GIT_CONFIG_KEY_1": "gc.autoDetach",
            "GIT_CONFIG_VALUE_1": "false",
        }
        assert maintained(shallow_fetches(src, root / "plain", plain)) == 3  # the race's writer
        quiet = {**bare, **_tools.git_env(root / "quiet", "", bare)}
        argvs = shallow_fetches(src, root / "quiet", quiet)
        assert [a[0] for a in argvs].count("fetch") == 3, argvs
        assert maintained(argvs) == 0, argvs


def fetches(t: FakeTools) -> list[list[str]]:
    return [a for a in t.argvs if a[:2] == ["git", "fetch"] and "--no-tags" in a]


def test_a_pull_request_diffs_against_its_base() -> None:
    t = FakeTools()
    go("pull_request", t, ref="refs/pull/1/merge")
    assert ["git", "fetch", "-q", "--no-tags", "--depth=1", "origin", BASE_SHA] in fetches(t)
    (_, ci_env), _ = t.launched[0], t.launched[1]
    assert ci_env["SDLC_DIFF_BASE"] == BASE_SHA
    assert all("SDLC_DIFF_BASE" not in e for c, e in t.launched if c != "ci")


def test_a_push_diffs_against_what_it_moved_from() -> None:
    t = FakeTools()
    t.before = "e" * 40
    go("push", t, ref="refs/heads/topic")
    assert ["git", "fetch", "-q", "--no-tags", "--depth=1", "origin", "e" * 40] in fetches(t)
    assert t.launched[0][1]["SDLC_DIFF_BASE"] == "e" * 40


def test_a_new_branch_diffs_against_the_default_branch_tip() -> None:
    for before in (None, "0" * 40):
        t = FakeTools()
        t.before = before
        go("push", t, ref="refs/heads/topic")
        assert ["git", "fetch", "-q", "--no-tags", "--depth=1", "origin", "main"] in fetches(t)
        assert t.launched[0][1]["SDLC_DIFF_BASE"] == DEFAULT_TIP


def test_a_dispatch_has_no_base() -> None:
    t = FakeTools()
    go("workflow_dispatch", t)
    assert not fetches(t) and "SDLC_DIFF_BASE" not in t.launched[0][1]


def test_a_malformed_base_cannot_run() -> None:
    for bad in ("--upload-pack=x", "ABCDEF" * 7, "abc123"):
        t = FakeTools()
        t.pr_base = bad
        assert "not a commit sha" in refusal("pull_request", t, ref="refs/pull/1/merge")
        assert not fetches(t) and not t.launched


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
