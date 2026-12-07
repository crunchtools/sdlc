#!/usr/bin/env python3
"""`sdlc deploy` via the robot must deploy only a signed release and believe only the robot.

Pins sdlc_jobs/life/deploy.py against a fake RT (REST2: tickets with a body, a
history in pages, a search that can hide tickets) and fake skopeo, cosign and
git. The artifact: the version from the release tag, never an inherited label;
refused unsigned, labelled with another commit, untagged or unpublished; and
verified again by every step. The ticket: only one in flight for this service
and commit is adopted, a resolved or stalled one never is, another commit in
flight is refused whatever its subject. The verdict: the robot's newest comment
"Deployed." of this commit with the release's digest is a 0; a ticket resolved
by hand, a stale "Deployed." under a newer refusal, or another digest is a 1;
stalled is a 1 with its last word; still `new` after five minutes is a 2.
The ssh path has its own suite, tests/test_life_deploy_ssh.py. Nothing reaches the
network or a real RT.

Run: tests/test_life_deploy.py   (needs python3 only)
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sdlc_jobs import _core
from sdlc_jobs._core import CANNOT_RUN, CLEAN, FOUND, CannotRunError, Response
from sdlc_jobs.life import _hosts, deploy
from sdlc_jobs.life._journal import Journal
from sdlc_jobs.life._runner import RefusedError, Run, WaitExpiredError, plan, run_steps

REPO = "crunchtools/demo"
SERVICE = "demo.example.org"
VERSION = "1.2.3"
OLDER = "1.2.2"
COMMIT = "a" * 40
OTHER = "b" * 40  # v1.2.2's commit, and v1.2.3's annotated tag object
DIGEST = "sha256:" + "c" * 64
OLD_DIGEST = "sha256:" + "d" * 64
PLATFORM = "sha256:" + "e" * 64  # the amd64 manifest in DIGEST's index
STRANGER = "sha256:" + "f" * 64
ROBOT = "deployer"
RT_URL = "https://rt.example.org"
PYPROJECT = f'[tool.sdlc.deploy]\nvia = "robot"\nservice = "{SERVICE}"\n'
REGISTRY = (
    f'[service."{SERVICE}"]\nrepo = "{REPO}"\n[service."other.example.org"]\nrepo = "x/y"\n'
).encode()
HISTORY_PAGE = deploy.PAGE


def deployed(commit: str = COMMIT, digest: str = DIGEST) -> str:
    return (
        f"Deployed. {SERVICE}.service is running {commit[:7]} (built from {commit[:12]}, "
        f"version {VERSION}, digest {digest}, image sha256:0123456789ab), verified for 60s."
    )


def proc(rc: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], rc, out, err)


class FakeRegistry(deploy.Registry):
    """skopeo, git and cosign answered from what a test sets: two releases, v1.2.2 a
    lightweight tag and v1.2.3 an annotated one, with :latest on v1.2.3."""

    def __init__(self) -> None:
        # An inherited base-image label that names no release of this repo.
        base = {"org.opencontainers.image.version": "3.14.10", "version": "3.0.1"}
        self.images = {
            VERSION: (DIGEST, {**base, deploy.REVISION: COMMIT}),
            OLDER: (OLD_DIGEST, {**base, deploy.REVISION: OTHER}),
        }
        self.latest = VERSION
        self.tags = (
            f"{OTHER}\trefs/tags/v{OLDER}\n"
            f"{OTHER}\trefs/tags/v{VERSION}\n{COMMIT}\trefs/tags/v{VERSION}^{{}}\n"
        )
        self.cosign = proc()
        self.signer: str | None = None  # the key cosign verifies; None, any key
        self.calls: list[list[str]] = []
        self.forced: subprocess.CompletedProcess[str] | None = None  # every tool's answer

    def run(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        if self.forced is not None:
            return self.forced
        if argv[0] == "git":
            return proc(out=self.tags)
        if argv[0] == "cosign":
            return self.verify(argv)
        ref = argv[-1].removeprefix("docker://")
        if "--raw" in argv:
            return proc(out=json.dumps({"manifests": [{"digest": PLATFORM}]}))
        tag = ref.rpartition(":")[2]
        found = self.images.get(self.latest if tag == "latest" else tag)
        if found is None:
            return proc(1, err="manifest unknown")
        return proc(out=json.dumps({"Digest": found[0], "Labels": found[1]}))

    def verify(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        """`cosign`, or a refusal when `signer` is set and the --key given is not it."""
        key = Path(argv[argv.index("--key") + 1]).read_text()
        if self.signer not in (None, key):
            return proc(1, err="Error: no matching signatures")
        return self.cosign


class FakeRt:
    """RT's REST2 and the robot's registry, as deploy's Http asks them: tickets with a
    body and comments, searched and paged; and the registry file, or a fetch that fails."""

    def __init__(self, registry: bytes | None = REGISTRY) -> None:
        self.registry = registry
        self.tickets: dict[int, dict] = {}
        self.statuses: dict[int, list[str]] = {}  # what successive polls answer
        self.filed: list[dict] = []
        self.auth: set[str] = set()
        self.asked: list[str] = []
        self.hidden = False  # a token that cannot see the queue's tickets
        self.robot_says: list[tuple[str, str]] = []  # written on each ticket filed

    def add(
        self,
        status: str,
        comments: Sequence[tuple[str, str]] = (),
        *,
        commit: str = COMMIT,
        service: str = SERVICE,
        subject: str = f"Deploy {SERVICE} {VERSION}",
    ) -> int:
        number = 100 + len(self.tickets)
        text = f"service: {service}\nrepo: {REPO}\ncommit: {commit}\n"
        self.tickets[number] = {
            "subject": subject,
            "status": status,
            "body": text,
            "comments": list(comments),
        }
        return number

    def __call__(
        self, method: str, url: str, headers: Mapping[str, str], payload: bytes | None
    ) -> Response:
        parts = urllib.parse.urlsplit(url)
        if parts.netloc == "raw.githubusercontent.com":
            if self.registry is None:
                raise CannotRunError(f"GET {url}: no route to host")
            return Response(200, self.registry)
        self.auth.add(headers["Authorization"])
        self.asked.append(url)
        assert url.startswith(f"{RT_URL}/REST/2.0/"), url
        path, query = parts.path.removeprefix("/REST/2.0"), urllib.parse.parse_qs(parts.query)
        doc = json.loads(payload) if method == "POST" and payload else None
        return Response(200, json.dumps(self.answer(path, query, doc)).encode())

    def answer(self, path: str, query: dict, doc: dict | None) -> object:
        words = path.strip("/").split("/")
        number = int(words[1]) if len(words) > 1 else 0
        if doc is not None:
            self.filed.append(doc)
            filed = self.add("new", self.robot_says, subject=doc["Subject"])
            self.tickets[filed]["body"] = doc["Content"]
            return {"id": filed}
        if words == ["tickets"]:
            return {"items": self.page(self.search(query["query"][0]), query)}
        if words == ["ticket", str(number)]:
            script = self.statuses.get(number)
            if script:
                self.tickets[number]["status"] = script.pop(0) if len(script) > 1 else script[0]
            return {"Status": self.tickets[number]["status"]}
        if words[-1:] == ["history"]:
            return {"items": self.page(self.history(number), query)}
        ticket, i = divmod(number, 1000)
        t = self.tickets[ticket]
        text = t["body"] if i == 0 else t["comments"][i - 1][1]
        content = base64.b64encode(text.encode()).decode()
        return {"items": [{"ContentType": "text/plain", "Content": content}]}

    def history(self, number: int) -> list[dict]:
        made = {"id": number * 1000, "Type": "Create", "Creator": {"Name": "scott"}}
        said = [
            {"id": number * 1000 + i, "Type": "Comment", "Creator": {"Name": who}}
            for i, (who, _) in enumerate(self.tickets[number]["comments"], start=1)
        ]
        return [made, *said, {"id": 1, "Type": "Status", "Creator": {"Name": ROBOT}}]

    @staticmethod
    def page(items: list[dict], query: dict) -> list[dict]:
        per, page = int(query["per_page"][0]), int(query["page"][0])
        return items[(page - 1) * per : page * per]

    def search(self, sql: str) -> list[dict]:
        if self.hidden:
            return []
        out = []
        for number, t in sorted(self.tickets.items(), reverse=True):
            if f"id = {number}" in sql or (
                "Status = 'new' OR Status = 'open'" in sql and t["status"] in ("new", "open")
            ):
                out.append({"id": str(number), "Status": t["status"]})
        return out


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def time(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        self.now += s


def hosts(robot: str | None = ROBOT) -> Callable[[], _hosts.Hosts]:
    return lambda: _hosts.Hosts(rt_url=RT_URL, rt_queue="Deploy", rt_robot=robot)


def setup(
    tmp: str,
    pyproject: str = PYPROJECT,
    registry: bytes | None = REGISTRY,
    robot: str | None = ROBOT,
    version: str | None = None,
) -> tuple[deploy.Deploy, FakeRegistry, FakeRt, Run]:
    root = Path(tmp)
    (root / "pyproject.toml").write_text(pyproject)
    secrets = root / "secrets"
    secrets.mkdir()
    (secrets / "rt").write_text("rt-token\n")
    reg, rt, clock = FakeRegistry(), FakeRt(registry), Clock()
    d = deploy.Deploy(
        root, REPO, version, reg, http=rt, hosts=hosts(robot), timer=(clock.time, clock.sleep)
    )
    run = Run("deploy", [], out=io.StringIO(), secrets_root=secrets)
    return d, reg, rt, run


def said(run: Run) -> str:
    assert isinstance(run.out, io.StringIO)
    return run.out.getvalue()


def go(d: deploy.Deploy, run: Run) -> int:
    return run_steps(run, deploy.steps(d))


def deploys(rt: FakeRt, *comments: tuple[str, str]) -> None:
    """The next ticket filed goes new, open, resolved, with `comments` from the robot."""
    rt.robot_says = list(comments)
    rt.statuses[100 + len(rt.tickets)] = ["new", "open", "resolved"]


def raises(exc_type: type[BaseException], fn: Callable[[], object]) -> str:
    try:
        fn()
    except exc_type as exc:
        return str(exc)
    raise AssertionError(f"expected {exc_type.__name__}")


def result(run: Run) -> dict:
    return json.loads(said(run).strip().splitlines()[-1])


# ------------------------------------------------------------------ the whole run


def test_a_release_the_robot_deploys_is_a_0_with_the_ticket_it_filed() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, _reg, rt, run = setup(tmp)
        deploys(rt, (ROBOT, deployed()))
        assert go(d, run) == CLEAN, said(run)
        assert rt.filed == [
            {
                "Queue": "Deploy",
                "Subject": f"Deploy {SERVICE} {VERSION}",
                "ContentType": "text/plain",
                "Content": f"service: {SERVICE}\nrepo: {REPO}\ncommit: {COMMIT}\n",
            }
        ]
        last = result(run)
        assert last["ticket"] == "RT#100" and last["commit"] == COMMIT
        assert last["digest"] == DIGEST and last["running"] == DIGEST
        assert rt.auth == {"token rt-token"}


def test_a_ticket_in_flight_for_this_release_is_adopted_never_filed_twice() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, _reg, rt, run = setup(tmp)
        number = rt.add("open", [(ROBOT, deployed())])
        rt.statuses[number] = ["open", "resolved"]
        assert go(d, run) == CLEAN, said(run)
        assert rt.filed == []
        assert f"adopted RT#{number}, in flight" in said(run)
        assert result(run)["ticket"] == f"RT#{number}"


def test_a_resolved_ticket_is_history_and_a_fresh_one_is_filed() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, _reg, rt, run = setup(tmp)
        old = rt.add("resolved", [(ROBOT, deployed())])
        deploys(rt, (ROBOT, deployed()))
        assert go(d, run) == CLEAN, said(run)
        assert len(rt.filed) == 1
        assert result(run)["ticket"] != f"RT#{old}"


def test_a_rollback_to_an_older_release_files_its_own_ticket() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, _reg, rt, run = setup(tmp, version=OLDER)
        rt.add(
            "resolved",
            [(ROBOT, deployed(OTHER, OLD_DIGEST))],
            commit=OTHER,
            subject=f"Deploy {SERVICE} {OLDER}",
        )
        rt.add("resolved", [(ROBOT, deployed())])
        deploys(rt, (ROBOT, deployed(OTHER, OLD_DIGEST)))
        assert go(d, run) == CLEAN, said(run)
        assert rt.filed[0]["Content"].endswith(f"commit: {OTHER}\n")
        assert result(run)["version"] == OLDER


def test_a_hand_closed_or_stalled_ticket_never_blocks_the_release() -> None:
    for status in ("resolved", "stalled"):
        with tempfile.TemporaryDirectory() as tmp:
            d, _reg, rt, run = setup(tmp)
            rt.add(status, [("scott", "closing, looks done")])
            deploys(rt, (ROBOT, deployed()))
            assert go(d, run) == CLEAN, (status, said(run))
            assert len(rt.filed) == 1


def test_another_commit_in_flight_for_the_service_is_refused_whatever_its_subject() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, _reg, rt, run = setup(tmp)
        rt.add("open", commit=OTHER, subject="please deploy demo, thanks")
        assert go(d, run) == FOUND
        assert rt.filed == []
        assert "already in flight" in said(run)


def test_a_ticket_in_flight_for_another_service_is_not_this_ones() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, _reg, rt, run = setup(tmp)
        rt.add("open", service="other.example.org", commit=OTHER)
        deploys(rt, (ROBOT, deployed()))
        assert go(d, run) == CLEAN, said(run)
        assert len(rt.filed) == 1


def test_a_token_that_cannot_see_the_queue_is_a_2() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, _reg, rt, run = setup(tmp)
        rt.hidden = True
        assert go(d, run) == CANNOT_RUN
        assert "cannot see the queue's tickets" in said(run)


def test_the_wait_judges_the_ticket_its_run_filed_from_the_journal() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, _reg, rt, _run = setup(tmp)
        secrets = Path(tmp) / "secrets"
        deploys(rt, (ROBOT, deployed()))

        def step(name: str) -> Run:
            journal = Journal("deploy", root=Path(tmp), run_id="r1")
            run = Run("deploy", [], out=io.StringIO(), secrets_root=secrets, journal=journal)
            assert run_steps(run, deploy.steps(d), only=name) == CLEAN, said(run)
            return run

        step("ticket")
        rt.tickets[100]["status"] = "resolved"  # the robot answered between the containers
        assert result(step("wait"))["ticket"] == "RT#100"


# ------------------------------------------------------------------ the robot's answer


def test_a_ticket_resolved_by_hand_without_the_robots_proof_is_a_1() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, _reg, rt, run = setup(tmp)
        deploys(rt, ("scott", "closing, looks done"))
        assert go(d, run) == FOUND
        assert "closed by hand is not a deploy" in said(run)


def test_a_deployed_comment_from_anyone_but_the_robot_proves_nothing() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, _reg, rt, run = setup(tmp)
        deploys(rt, ("scott", deployed()))
        assert go(d, run) == FOUND
        # Only the robot's own comments are ever opened: the body, and nothing of scott's.
        opened = [url for url in rt.asked if "/transaction/" in url]
        assert all("/transaction/100000/" in url for url in opened), opened


def test_an_older_deployed_under_a_newer_robot_refusal_proves_nothing() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, _reg, rt, run = setup(tmp)
        deploys(rt, (ROBOT, deployed()), (ROBOT, "Refused, and nothing was changed."))
        assert go(d, run) == FOUND


def test_without_the_robots_rt_user_nothing_is_filed() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, _reg, rt, run = setup(tmp, robot=None)
        assert go(d, run) == CANNOT_RUN
        assert "names no rt.robot" in said(run)
        assert rt.filed == []


def test_the_robots_deployed_comment_for_another_commit_proves_nothing() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, _reg, rt, run = setup(tmp)
        deploys(rt, (ROBOT, deployed(OTHER)))
        assert go(d, run) == FOUND


def test_the_robot_running_another_digest_is_a_1_naming_both() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, _reg, rt, run = setup(tmp)
        deploys(rt, (ROBOT, deployed(digest=STRANGER)))
        assert go(d, run) == FOUND
        assert STRANGER in said(run) and DIGEST in said(run)


def test_the_robot_running_the_releases_platform_manifest_is_a_0() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, _reg, rt, run = setup(tmp)
        deploys(rt, (ROBOT, deployed(digest=PLATFORM)))
        assert go(d, run) == CLEAN, said(run)
        assert result(run)["running"] == PLATFORM


def test_a_deployed_comment_naming_no_digest_is_a_1() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, _reg, rt, run = setup(tmp)
        deploys(rt, (ROBOT, deployed(digest="none reported")))
        assert go(d, run) == FOUND
        assert "names no digest" in said(run)


def test_a_ticket_for_this_release_does_not_hide_another_commit_in_flight() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, _reg, rt, run = setup(tmp)
        older = rt.add("open", commit=OTHER)
        rt.add("open")
        assert go(d, run) == FOUND
        assert f"RT#{older} is already in flight" in said(run)


def test_a_release_manifest_that_cannot_be_read_is_a_2() -> None:
    art = deploy.Artifact(REPO, VERSION, COMMIT, DIGEST)
    for answer in (proc(1, err="unauthorized"), proc(out="not json")):
        reg = FakeRegistry()
        reg.forced = answer
        raises(CannotRunError, lambda reg=reg: deploy.platforms(reg, art))


def test_already_deployed_naming_the_commit_is_a_0_with_the_digest_unproven() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, _reg, rt, run = setup(tmp)
        text = f"Already deployed. {SERVICE}.service was already running {COMMIT[:7]} (image x)."
        deploys(rt, (ROBOT, text))
        assert go(d, run) == CLEAN, said(run)
        assert "running digest is unproven" in said(run)
        assert result(run)["running"] is None


def test_the_proof_is_found_past_the_first_page_of_history() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, _reg, rt, run = setup(tmp)
        chatter = [("scott", f"note {n}") for n in range(HISTORY_PAGE + 5)]
        deploys(rt, *chatter, (ROBOT, deployed()))
        assert go(d, run) == CLEAN, said(run)


def test_a_stalled_ticket_is_a_1_with_the_robots_last_word_alone() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, _reg, rt, run = setup(tmp)
        rt.robot_says = [(ROBOT, f"note {n}") for n in range(5)]
        rt.robot_says.append((ROBOT, "Rolled back to 1111111 and verified.\nlast output: boom"))
        rt.statuses[100] = ["new", "stalled"]
        assert go(d, run) == FOUND
        assert "handed back by the robot" in said(run)
        assert "last output: boom" in said(run)
        # The body, and the robot's last word: nothing older is opened.
        opened = {
            url.split("/transaction/")[1].split("/")[0]
            for url in rt.asked
            if "/transaction/" in url
        }
        assert opened == {"100000", "100006"}, opened


def test_the_robot_refusing_a_wrong_service_name_is_a_1_that_says_so() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        # The registry unreadable, so only the robot can judge the name.
        d, _reg, rt, run = setup(tmp, registry=None)
        refusal = (
            "Refused, and nothing was changed.\n\nservice 'demo.example.org' is not in the "
            "registry; it holds: other.example.org"
        )
        rt.robot_says = [(ROBOT, refusal)]
        rt.statuses[100] = ["stalled"]
        assert go(d, run) == FOUND
        assert "could not be read" in said(run)
        assert "not in its registry" in said(run)


def test_a_ticket_still_new_after_five_minutes_is_a_2() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, _reg, _rt, run = setup(tmp)
        assert go(d, run) == CANNOT_RUN
        assert "still new after 300s" in said(run)


def test_a_robot_that_takes_it_and_never_answers_is_a_2() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, _reg, rt, run = setup(tmp)
        rt.add("open")
        run.current, run.declared = "wait", ("rt",)
        msg = raises(WaitExpiredError, lambda: d.wait(run))
        assert "never came" in msg


# ------------------------------------------------------------------ the artifact


def test_the_version_is_the_newest_tag_never_an_inherited_label() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, reg, rt, run = setup(tmp)
        deploys(rt, (ROBOT, deployed()))
        assert go(d, run) == CLEAN, said(run)
        assert result(run)["version"] == VERSION
        assert any(c[-1].endswith(":latest") for c in reg.calls)


def test_the_newest_tag_that_is_not_latest_asks_for_a_version() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, reg, rt, run = setup(tmp)
        reg.latest = OLDER
        assert go(d, run) == FOUND
        assert "--version" in said(run)
        assert rt.filed == []


def test_an_unsigned_digest_is_refused_before_any_ticket() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, reg, rt, run = setup(tmp)
        reg.cosign = proc(1, err="Error: no matching signatures: invalid signature")
        assert go(d, run) == FOUND
        assert "does not verify against the fleet key" in said(run)
        assert rt.filed == [] and rt.auth == set()


def test_sdlc_image_verifies_against_sdlc_key() -> None:
    # quay.io/crunchtools/sdlc is signed by sdlc's own key (scripts/self.sh), never the fleet's.
    art = deploy.Artifact("crunchtools/sdlc", VERSION, COMMIT, DIGEST)
    assert art.image == _core.SDLC_IMAGE
    labels = {deploy.REVISION: COMMIT}
    reg = FakeRegistry()
    reg.signer = _core.SDLC_PUBLIC_KEY
    deploy.verify(reg, art, labels)
    reg.signer = _core.FLEET_PUBLIC_KEY
    assert "does not verify against sdlc's key" in raises(
        RefusedError, lambda: deploy.verify(reg, art, labels)
    )


def test_other_image_never_takes_sdlc_key() -> None:
    art = deploy.Artifact(REPO, VERSION, COMMIT, DIGEST)
    reg = FakeRegistry()
    reg.signer = _core.SDLC_PUBLIC_KEY
    assert "does not verify against the fleet key" in raises(
        RefusedError, lambda: deploy.verify(reg, art, {deploy.REVISION: COMMIT})
    )


def test_the_ticket_step_verifies_the_release_again() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, reg, rt, run = setup(tmp)
        assert run_steps(run, deploy.steps(d), only="resolve") == CLEAN
        # Between the containers, the tag moves to an unsigned image of another commit.
        reg.images[VERSION] = (STRANGER, {deploy.REVISION: OTHER})
        reg.tags = f"{OTHER}\trefs/tags/v{VERSION}\n"
        reg.cosign = proc(1, err="Error: no matching signatures")
        assert run_steps(run, deploy.steps(d), only="ticket") == FOUND
        assert rt.filed == []


def test_cosign_that_cannot_run_is_a_2_not_a_refusal() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, reg, _rt, run = setup(tmp)
        reg.cosign = proc(1, err="Get https://quay.io/v2/: dial tcp: i/o timeout")
        assert go(d, run) == CANNOT_RUN


def test_a_digest_labelled_with_another_commit_is_refused() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, reg, rt, run = setup(tmp)
        reg.images[VERSION][1][deploy.REVISION] = OTHER
        assert go(d, run) == FOUND
        assert "not that release's image" in said(run)
        assert rt.filed == []


def test_no_tag_or_no_image_is_refused() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, reg, _rt, run = setup(tmp, version="9.9.9")
        assert go(d, run) == FOUND
        assert "has no tag v9.9.9" in said(run)
    with tempfile.TemporaryDirectory() as tmp:
        d, reg, _rt, run = setup(tmp, version=OLDER)
        del reg.images[OLDER]
        assert go(d, run) == FOUND
        assert "never published" in said(run)


def test_no_release_tag_at_all_and_no_version_is_refused() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, reg, rt, run = setup(tmp)
        reg.tags = f"{OTHER}\trefs/tags/nightly\n{OTHER}\trefs/tags/v1.2\n"
        assert go(d, run) == FOUND
        assert "has no tag vX.Y.Z" in said(run)
        assert rt.filed == [] and rt.auth == set()


def test_tags_peel_annotated_and_read_lightweight() -> None:
    assert deploy.tags(FakeRegistry(), REPO) == {VERSION: COMMIT, OLDER: OTHER}


# ------------------------------------------------------------------ the registry and config


def test_a_service_not_in_the_robots_registry_is_refused_before_filing() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        wrong = PYPROJECT.replace(SERVICE, "demo")
        d, _reg, rt, run = setup(tmp, pyproject=wrong)
        assert go(d, run) == FOUND
        assert "'demo' is not in the deploy robot's registry" in said(run)
        assert f"{REPO}'s row is {SERVICE}" in said(run)
        assert rt.filed == []


def test_a_registry_row_for_another_repo_is_refused() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, _reg, _rt, run = setup(tmp, pyproject=PYPROJECT.replace(SERVICE, "other.example.org"))
        assert go(d, run) == FOUND
        assert "deploys 'x/y'" in said(run)


def test_config_is_checked() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "pyproject.toml").write_text("[tool.sdlc]\n")
        assert "declares no [tool.sdlc.deploy]" in raises(RefusedError, lambda: deploy.config(root))
        bad = {
            'via = "ftp"\nservice = "s"': "via must be one of",
            'via = "robot"\nservice = "-x"': "container name",
            'via = "robot"\nservice = "s"\ncolour = 1': "keys sdlc does not know",
            'via = "robot"\nservice = "s"\nunit = "s.service"': 'only to via = "ssh"',
            'via = "ssh"\nservice = "s"\nhost = "web"\nunit = "s.service"\n'
            'health = { port = 8080, path = "/x;rm" }': "health.path",
        }
        for body, why in bad.items():
            (root / "pyproject.toml").write_text(f"[tool.sdlc.deploy]\n{body}\n")
            msg = raises(CannotRunError, lambda: deploy.config(root))
            assert why in msg, (body, msg)
        (root / "pyproject.toml").write_text(
            '[tool.sdlc.deploy]\nvia = "ssh"\nservice = "s"\nhost = "web"\n'
            'unit = "s.service"\nhealth = { port = 8080, path = "/health" }\n'
        )
        cfg = deploy.config(root)
        assert (cfg.via, cfg.host, cfg.unit, cfg.port, cfg.path, cfg.settle) == (
            "ssh",
            "web",
            "s.service",
            8080,
            "/health",
            deploy.DEFAULT_SETTLE,
        )


def test_the_hosts_file_names_the_robot() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "hosts.toml"
        path.write_text(f'[rt]\nurl = "{RT_URL}"\nqueue = "Deploy"\nrobot = "{ROBOT}"\n')
        path.chmod(0o600)
        assert _hosts.load(path).rt_robot == ROBOT
        path.write_text('[rt]\nrobot = "-oops"\n')
        raises(CannotRunError, lambda: _hosts.load(path))


def test_the_plan_mounts_rt_only_where_a_step_reads_it() -> None:
    d = deploy.Deploy(Path("."), REPO, None, FakeRegistry())
    assert [line.split("\t") for line in plan("deploy", deploy.steps(d), None)] == [
        ["resolve", ""],
        ["ticket", "rt"],
        ["wait", "rt"],
    ]


def test_rt_refusing_or_garbling_an_answer_is_a_2() -> None:
    for answer in (Response(401, b"{}"), Response(200, b"<html>login</html>")):
        rt = deploy.Rt(RT_URL, "Deploy", "tok", lambda *_a, answer=answer: answer)
        raises(CannotRunError, lambda rt=rt: rt.status(1))


def test_skopeo_that_cannot_answer_is_a_2_never_a_missing_image() -> None:
    bad = (
        proc(1, err="connection refused"),
        proc(out="not json"),
        proc(out="[]"),
        proc(out=json.dumps({"Digest": DIGEST})),
        proc(out=json.dumps({"Digest": DIGEST, "Labels": ["x"]})),
        proc(out=json.dumps({"Digest": DIGEST, "Labels": {"version": 3}})),
        proc(out=json.dumps({"Labels": {}})),
    )
    for answer in bad:
        reg = FakeRegistry()
        reg.forced = answer
        raises(CannotRunError, lambda reg=reg: deploy.inspect(reg, f"quay.io/{REPO}:1.0.0"))


def test_the_entry_carries_version_to_the_artifact_and_refuses_a_malformed_one() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, reg, _rt, _run = setup(tmp)
        argv = ["--step", "resolve", "--run", "r1", "--version", OLDER]
        with contextlib.redirect_stdout(io.StringIO()):
            assert deploy.main(argv, d) == CLEAN
        inspected = [c[-1] for c in reg.calls if c[0] == "skopeo"]
        assert inspected == [f"docker://quay.io/{REPO}:{OLDER}"], inspected
        msg = raises(CannotRunError, lambda: deploy.main(["--plan", "--version", "1.2"], d))
        assert "wants X.Y.Z" in msg


def test_a_listing_past_the_page_cap_is_a_2_never_a_partial_answer() -> None:
    full = {"items": [{"id": str(n), "Status": "open"} for n in range(deploy.PAGE)]}
    rt = deploy.Rt(RT_URL, "Deploy", "tok", lambda *_a: Response(200, json.dumps(full).encode()))
    msg = raises(CannotRunError, rt.live)
    assert f"ran past {deploy.SEARCH_PAGES} pages" in msg


def test_the_in_flight_search_reads_every_page() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d, _reg, rt, run = setup(tmp)
        live = rt.add("open", commit=OTHER)
        for _ in range(deploy.PAGE + 5):
            rt.add("new", service="other.example.org")
        assert go(d, run) == FOUND
        assert f"RT#{live}" in said(run)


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
