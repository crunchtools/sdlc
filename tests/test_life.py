#!/usr/bin/env python3
"""`sdlc_jobs/life/` must run a command's steps, read the hosts file and say 0, 1 or 2.

Pins the step runner (resume, --until, waits, the 1-then-2 rule, the STOPPED message,
--resume refs), the journal (written, absent, unwritable), the hosts file (shape, mode,
refused values), the credential reader and the package entry `dispatch`. Every path is
under a temporary directory and every name is a reserved example; nothing reads the real
/run or ~/.config, and nothing reaches the network.

Run: tests/test_life.py   (needs python3 only)
"""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import types
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sdlc_jobs import life
from sdlc_jobs._core import CANNOT_RUN, CannotRunError
from sdlc_jobs.life import _hosts, _mounts, _runner, _secrets
from sdlc_jobs.life._journal import Journal
from sdlc_jobs.life._runner import RefusedError, Run, Step, WaitExpiredError

REF = "crunchtools/demo#5"


def new_run(
    argv: list[str] | None = None, until: str | None = None, journal: Journal | None = None
) -> Run:
    argv = argv if argv is not None else ["--flag"]
    return Run("release", argv, until=until, out=io.StringIO(), journal=journal)


def output(run: Run) -> str:
    out = run.out
    assert isinstance(out, io.StringIO)
    return out.getvalue()


def recorder(
    calls: list[str], name: str, *, done: bool = False, fail: BaseException | None = None
) -> Step:
    def run(_r: Run) -> None:
        calls.append(f"run:{name}")
        if fail is not None:
            raise fail

    return Step(name, run, done=lambda _r: done)


def raises(exc_type: type[BaseException], fn: Callable[[], object]) -> str:
    try:
        fn()
    except exc_type as exc:
        return str(exc)
    raise AssertionError(f"{exc_type.__name__} was not raised")


def write_hosts(tmp: Path, text: str, mode: int = 0o600) -> Path:
    path = tmp / "hosts.toml"
    path.write_text(text)
    path.chmod(mode)
    return path


def refused_hosts(text: str) -> str:
    with tempfile.TemporaryDirectory() as d:
        return raises(CannotRunError, lambda: _hosts.load(write_hosts(Path(d), text)))


# --- runner -----------------------------------------------------------------


def test_resume_skips_done_steps() -> None:
    calls: list[str] = []
    steps = [recorder(calls, "a", done=True), recorder(calls, "b"), recorder(calls, "c", done=True)]
    run = new_run()
    assert _runner.run_steps(run, steps) == 0
    assert calls == ["run:b"]
    text = output(run)
    assert "== a: already done" in text
    assert "== b\n" in text
    assert "== c: already done" in text


def test_until_stops_after_the_named_step() -> None:
    calls: list[str] = []
    steps = [recorder(calls, "a"), recorder(calls, "b"), recorder(calls, "c")]
    run = new_run(until="b")
    assert _runner.run_steps(run, steps) == 0
    assert calls == ["run:a", "run:b"]
    assert "sdlc release: stopped after b, as --until asked" in output(run)


def test_until_that_is_not_a_step_cannot_run() -> None:
    steps = [recorder([], "a")]
    msg = raises(CannotRunError, lambda: _runner.run_steps(new_run(until="zzz"), steps))
    assert "--until zzz" in msg


def test_duplicate_step_names_cannot_run() -> None:
    steps = [recorder([], "a"), recorder([], "a")]
    msg = raises(CannotRunError, lambda: _runner.run_steps(new_run(), steps))
    assert "twice" in msg


def fake_time() -> tuple[Callable[[], float], Callable[[float], None], list[float]]:
    now = [0.0]
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    return (lambda: now[0]), sleep, slept


def test_wait_for_timeout_is_a_wait_expired() -> None:
    clock, sleep, slept = fake_time()
    msg = raises(
        WaitExpiredError,
        lambda: _runner.wait_for(
            lambda: None,
            _runner.Wait("the build", "https://example.org/runs/1", timeout=10, every=4),
            timer=(clock, sleep),
        ),
    )
    assert "the build" in msg
    assert "https://example.org/runs/1" in msg
    assert slept == [4, 4, 2]
    assert issubclass(WaitExpiredError, CannotRunError)


def test_step_that_waits_out_is_a_2() -> None:
    clock, sleep, _ = fake_time()

    def waits(_r: Run) -> None:
        _runner.wait_for(
            lambda: None,
            _runner.Wait("the merge", "https://example.org/pr/1", timeout=3, every=1),
            timer=(clock, sleep),
        )

    run = new_run()
    assert _runner.run_steps(run, [Step("merge", waits)]) == CANNOT_RUN
    assert "STOPPED at merge: COULD NOT RUN: waited 3s for the merge" in output(run)


def test_wait_for_returns_the_probe_value() -> None:
    clock, sleep, _ = fake_time()
    answers = iter([None, None, "ready"])
    got = _runner.wait_for(
        lambda: next(answers),
        _runner.Wait("x", "https://example.org", timeout=60, every=1),
        timer=(clock, sleep),
    )
    assert got == "ready"


def test_wait_for_probe_refusal_propagates() -> None:
    clock, sleep, _ = fake_time()

    def probe() -> None:
        raise RefusedError("checks failed")

    msg = raises(
        RefusedError,
        lambda: _runner.wait_for(
            probe,
            _runner.Wait("x", "https://example.org", timeout=60, every=1),
            timer=(clock, sleep),
        ),
    )
    assert msg == "checks failed"


def test_refused_then_undo_cannot_run_is_a_2() -> None:
    def undo(_r: Run) -> None:
        raise CannotRunError("rollback failed")

    def run(_r: Run) -> None:
        raise RefusedError("guard said no")

    run_ = new_run()
    assert _runner.run_steps(run_, [Step("deploy", run, undo=undo)]) == CANNOT_RUN
    lines = output(run_).splitlines()
    stopped = [ln for ln in lines if "STOPPED" in ln]
    assert len(stopped) == 1
    assert stopped[0] == "sdlc release: STOPPED at deploy: COULD NOT RUN: rollback failed"
    assert lines.index(stopped[0]) < lines.index("  after: guard said no")


def test_refused_with_successful_undo_is_a_1() -> None:
    calls: list[str] = []

    def run(_r: Run) -> None:
        raise RefusedError("guard said no")

    def undo(_r: Run) -> None:
        calls.append("undo")

    run_ = new_run()
    assert _runner.run_steps(run_, [Step("deploy", run, undo=undo)]) == 1
    assert calls == ["undo"]
    assert "STOPPED at deploy: guard said no" in output(run_)


def test_refused_alone_is_a_1() -> None:
    assert _runner.run_steps(new_run(), [recorder([], "a", fail=RefusedError("no"))]) == 1


def test_cannot_run_is_a_2() -> None:
    run = new_run()
    steps = [recorder([], "a", fail=CannotRunError("no credential"))]
    assert _runner.run_steps(run, steps) == CANNOT_RUN
    assert "STOPPED at a: COULD NOT RUN: no credential" in output(run)


def test_unexpected_exception_is_a_2_not_a_crash() -> None:
    run = new_run()
    assert _runner.run_steps(run, [recorder([], "a", fail=KeyError("boom"))]) == CANNOT_RUN
    assert "COULD NOT RUN: KeyError:" in output(run)


def test_stopped_indents_later_lines_and_resumes_with_argv() -> None:
    run = new_run(["--until", "a", "x y"])
    steps = [recorder([], "a", fail=RefusedError("first\nsecond\nthird"))]
    assert _runner.run_steps(run, steps) == 1
    lines = output(run).splitlines()
    i = lines.index("sdlc release: STOPPED at a: first")
    assert lines[i + 1 : i + 3] == ["  second", "  third"]
    assert lines[-1] == "  resume: sdlc release --until a 'x y'"


def test_stopped_resume_uses_the_resume_ref() -> None:
    def run(r: Run) -> None:
        r.resume_ref = REF
        raise RefusedError("nope")

    run_ = new_run(until="b")
    assert _runner.run_steps(run_, [Step("a", run), recorder([], "b")]) == 1
    assert output(run_).splitlines()[-1] == f"  resume: sdlc release --resume '{REF}' --until b"

    run2 = new_run()
    assert _runner.run_steps(run2, [Step("a", run)]) == 1
    assert output(run2).splitlines()[-1] == f"  resume: sdlc release --resume '{REF}'"


def test_result_is_the_last_line_on_success_only() -> None:
    run = new_run()
    run.result = {"b": 2, "a": 1}
    assert _runner.run_steps(run, [recorder([], "a")]) == 0
    assert output(run).splitlines()[-1] == '{"a": 1, "b": 2}'

    bad = new_run()
    bad.result = {"a": 1}
    assert _runner.run_steps(bad, [recorder([], "a", fail=RefusedError("no"))]) == 1
    assert '{"a": 1}' not in output(bad)


def test_parse_ref_accepts_owner_repo_n() -> None:
    assert _runner.parse_ref("crunchtools/demo#12") == ("crunchtools/demo", 12)


def test_parse_ref_refuses_bad_shapes() -> None:
    for bad in ("demo#1", "crunchtools/demo#0", "crunchtools/demo#1;rm", "-x/demo#1"):
        raises(CannotRunError, lambda bad=bad: _runner.parse_ref(bad))


def test_parser_rejects_an_until_that_is_not_a_step() -> None:
    p = _runner.parser("release", [recorder([], "a")])
    assert p.parse_args(["--until", "a"]).until == "a"
    err = io.StringIO()
    code = None
    with contextlib.redirect_stderr(err):
        try:
            p.parse_args(["--until", "zzz"])
        except SystemExit as exc:
            code = exc.code
    assert code == CANNOT_RUN
    assert "zzz" in err.getvalue()


def test_runner_main_refuses_a_resume_that_is_not_a_ref() -> None:
    argv = ["--step", "a", "--resume", "not-a-ref"]
    args = _runner.parser("release", [recorder([], "a")]).parse_args(argv)
    msg = raises(CannotRunError, lambda: _runner.main("release", argv, [recorder([], "a")], args))
    assert "--resume" in msg


# --- journal ----------------------------------------------------------------


def test_journal_records_steps_printed_and_status() -> None:
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        journal = Journal("release", root)
        run = new_run(journal=journal)
        assert _runner.run_steps(run, [recorder([], "a"), recorder([], "b", done=True)]) == 0
        doc = json.loads((root / "release.json").read_text())
    assert doc["command"] == "release"
    assert doc["status"] == 0
    assert [(s["step"], s["outcome"]) for s in doc["steps"]] == [("a", "done"), ("b", "skipped")]
    assert all(isinstance(s["seconds"], float | int) for s in doc["steps"])
    assert doc["printed"] == ["== a", "== b: already done"]


def test_journal_with_no_root_writes_nothing() -> None:
    with tempfile.TemporaryDirectory() as d:
        root = Path(d) / "absent"
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            journal = Journal("release", root)
            journal.step("a", "done", 0.1)
            journal.finish(0)
        assert not root.exists()
    assert err.getvalue() == ""


def test_journal_unwritable_warns_and_does_not_raise() -> None:
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        (root / "release.json.part").mkdir()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            journal = Journal("release", root)
            journal.step("a", "done", 0.1)
            journal.finish(0)
        assert not (root / "release.json").exists()
    assert "was not written" in err.getvalue()


# --- hosts ------------------------------------------------------------------


def test_hosts_no_file_is_empty() -> None:
    with tempfile.TemporaryDirectory() as d:
        h = _hosts.load(Path(d) / "absent.toml")
    assert not h.hosts
    assert not h.files
    assert h.desk_url is None
    assert "[host.web]" in raises(CannotRunError, lambda: h.host("web"))
    assert "desk.url" in raises(CannotRunError, lambda: h.need("desk.url"))


def test_hosts_loose_modes_cannot_run() -> None:
    for mode in (0o644, 0o640):
        with tempfile.TemporaryDirectory() as d:
            path = write_hosts(Path(d), "", mode)
            assert "0600" in raises(CannotRunError, lambda path=path: _hosts.load(path))


def test_hosts_mode_0600_parses() -> None:
    with tempfile.TemporaryDirectory() as d:
        assert not _hosts.load(write_hosts(Path(d), "", 0o600)).hosts


def test_hosts_directory_cannot_run() -> None:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "hosts.toml"
        path.mkdir()
        assert "regular file" in raises(CannotRunError, lambda: _hosts.load(path))


FULL = """
[desk]
url = "https://desk.example.org"

[rt]
url = "https://rt.example.org"
queue = "Deploy"

[host.web]
ssh = "deploy@web.example.org"
srv = "/srv"

[secrets]
github = "/run/user/1000/sdlc/github"
desk = "/run/user/1000/sdlc/desk"
rt = "/run/user/1000/sdlc/rt"
"""


def test_hosts_full_file_parses() -> None:
    with tempfile.TemporaryDirectory() as d:
        h = _hosts.load(write_hosts(Path(d), FULL))
    assert h.desk_url == "https://desk.example.org"
    assert h.rt_url == "https://rt.example.org"
    assert h.rt_queue == "Deploy"
    assert h.need("rt.queue") == "Deploy"
    assert h.host("web") == _hosts.Host("web", "deploy@web.example.org", "/srv")
    assert dict(h.files) == {
        "github": "/run/user/1000/sdlc/github",
        "desk": "/run/user/1000/sdlc/desk",
        "rt": "/run/user/1000/sdlc/rt",
    }


def test_hosts_refused_shapes() -> None:
    web = '[host.web]\nssh = "deploy@web.example.org"\nsrv = "/srv"\n'
    cases = {
        "unknown table": "[bogus]\nx = 1\n",
        "unknown desk key": '[desk]\ncolour = "red"\n',
        "ssh option": '[host.web]\nssh = "-oProxyCommand=touch /tmp/x"\nsrv = "/srv"\n',
        "ssh space": '[host.web]\nssh = "deploy@web.example.org -v"\nsrv = "/srv"\n',
        "relative srv": '[host.web]\nssh = "deploy@web.example.org"\nsrv = "relative/path"\n',
        "dotdot srv": '[host.web]\nssh = "deploy@web.example.org"\nsrv = "/srv/../etc"\n',
        "colon secret": '[secrets]\ngithub = "/run/a:b"\n',
        "comma secret": '[secrets]\ngithub = "/run/a,b"\n',
        "space secret": '[secrets]\ngithub = "/run/a b"\n',
        "unknown secret": '[secrets]\naws = "/run/aws"\n',
        "http desk": '[desk]\nurl = "http://desk.example.org"\n',
        "missing srv": '[host.web]\nssh = "deploy@web.example.org"\n',
        "invalid toml": "[desk\nurl =",
    }
    assert web  # the valid shape these vary
    for label, text in cases.items():
        try:
            refused_hosts(text)
        except AssertionError as exc:
            raise AssertionError(f"{label}: {exc}") from exc


# --- secrets ----------------------------------------------------------------


def test_credential_present_is_stripped() -> None:
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        (root / "github").write_text("  token-value\n")
        assert _secrets.credential("github", "pr", root=root) == "token-value"


def test_credential_missing_or_empty_names_both() -> None:
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        (root / "desk").write_text("\n")
        for name in ("rt", "desk"):
            msg = raises(
                CannotRunError, lambda name=name: _secrets.credential(name, "ticket", root=root)
            )
            assert name in msg
            assert "ticket" in msg


def test_credential_unknown_name_cannot_run() -> None:
    with tempfile.TemporaryDirectory() as d:
        raises(CannotRunError, lambda: _secrets.credential("aws", "pr", root=Path(d)))


# --- package ----------------------------------------------------------------


def test_mounts_lists_only_what_the_command_may_have() -> None:
    hosts = _hosts.Hosts(files={"github": "/h/github", "desk": "/h/desk", "rt": "/h/rt"})
    assert life.mounts("release", hosts) == [("github", "/h/github"), ("desk", "/h/desk")]
    assert life.mounts("test", hosts) == []
    raises(CannotRunError, lambda: life.mounts("nope", hosts))


def run_dispatch(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = life.dispatch(argv)
    return rc, out.getvalue(), err.getvalue()


def test_dispatch_command_without_a_module_is_a_2() -> None:
    # A command name with no module behind it, whichever phases have landed.
    commands = life.COMMANDS
    life.COMMANDS = (*commands, "unbuilt")
    try:
        rc, _, err = run_dispatch(["life", "unbuilt"])
    finally:
        life.COMMANDS = commands
    assert rc == CANNOT_RUN
    assert "not built yet" in err


def test_dispatch_unknown_command_is_a_2() -> None:
    rc, _, err = run_dispatch(["life", "bogus"])
    assert rc == CANNOT_RUN
    assert "usage" in err


def test_dispatch_life_mounts_prints_name_and_path() -> None:
    with tempfile.TemporaryDirectory() as d:
        path = write_hosts(
            Path(d), '[secrets]\ngithub = "/h/github"\nrt = "/h/rt"\ndesk = "/h/desk"\n'
        )
        saved = _mounts.HOSTS
        _mounts.HOSTS = path
        try:
            rc, out, _ = run_dispatch(["life-mounts", "release"])
        finally:
            _mounts.HOSTS = saved
    assert rc == 0
    assert out == "github\t/h/github\ndesk\t/h/desk\n"


def test_dispatch_life_mounts_with_loose_file_is_a_2() -> None:
    with tempfile.TemporaryDirectory() as d:
        path = write_hosts(Path(d), '[secrets]\ngithub = "/h/github"\n', 0o644)
        saved = _mounts.HOSTS
        _mounts.HOSTS = path
        try:
            rc, out, err = run_dispatch(["life-mounts", "release"])
        finally:
            _mounts.HOSTS = saved
    assert rc == CANNOT_RUN
    assert out == ""
    assert "COULD NOT RUN" in err


def test_credential_not_text_cannot_run() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "github").write_bytes(b"\xff\xfe\x00")
        msg = raises(CannotRunError, lambda: _secrets.credential("github", "merge", root=Path(tmp)))
        assert "github" in msg and "merge" in msg


SDLC = Path(__file__).resolve().parent.parent / "sdlc"


def run_sdlc(*argv: str) -> subprocess.CompletedProcess[str]:
    """The in-image script itself, as bin/sdlc runs it: `sdlc life ...`."""
    return subprocess.run(
        [sys.executable, str(SDLC), *argv], capture_output=True, text=True, check=False
    )


def test_sdlc_routes_life_to_dispatch_and_returns_its_status() -> None:
    # Before argparse: options that are the command's own reach it untouched.
    proc = run_sdlc("life", "bogus", "--until", "x")
    assert proc.returncode == CANNOT_RUN, proc.stderr
    assert "usage: sdlc life <command>" in proc.stderr
    proc = run_sdlc("life")
    assert proc.returncode == CANNOT_RUN, proc.stderr
    assert "usage: sdlc life <command>" in proc.stderr


def run_sdlc_with_hosts(hosts: Path, *argv: str) -> subprocess.CompletedProcess[str]:
    """The `sdlc` script as __main__, with the hosts file it reads moved to `hosts`."""
    code = (
        "import runpy, sys\n"
        "from pathlib import Path\n"
        "from sdlc_jobs.life import _mounts\n"
        "_mounts.HOSTS = Path(sys.argv[1])\n"
        "sys.argv = [sys.argv[2], *sys.argv[3:]]\n"
        "runpy.run_path(sys.argv[0], run_name='__main__')\n"
    )
    return subprocess.run(
        [sys.executable, "-c", code, str(hosts), str(SDLC), *argv],
        capture_output=True,
        text=True,
        check=False,
        cwd=SDLC.parent,
    )


def test_sdlc_life_mounts_reads_the_hosts_file() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        hosts = Path(tmp) / "hosts.toml"
        proc = run_sdlc_with_hosts(hosts, "life-mounts", "release")
        assert (proc.returncode, proc.stdout) == (0, ""), proc.stderr
        hosts.write_text('[secrets]\ngithub = "/h/github"\nrt = "/h/rt"\n')
        hosts.chmod(0o600)
        proc = run_sdlc_with_hosts(hosts, "life-mounts", "release")
        assert (proc.returncode, proc.stdout) == (0, "github\t/h/github\n"), proc.stderr
        hosts.chmod(0o644)
        proc = run_sdlc_with_hosts(hosts, "life-mounts", "release")
        assert proc.returncode == CANNOT_RUN, proc.stdout
        assert "0600" in proc.stderr


def test_dispatch_unknown_command_is_the_same_2_for_both_words() -> None:
    for word in ("life", "life-mounts"):
        rc, out, err = run_dispatch([word, "bogus"])
        assert (rc, out) == (CANNOT_RUN, ""), word
        assert "usage: sdlc life <command>" in err, (word, err)


# --- second-seat check: undo scope, foreign exits, per-step credentials ------


def test_done_that_raises_never_undoes() -> None:
    undone: list[str] = []

    def done(_r: Run) -> bool:
        raise CannotRunError("the forge did not answer")

    step = Step("deploy", lambda _r: None, done=done, undo=lambda _r: undone.append("undo"))
    run = new_run()
    assert _runner.run_steps(run, [step]) == CANNOT_RUN
    assert undone == []
    assert "STOPPED at deploy: COULD NOT RUN: the forge did not answer" in output(run)


def test_system_exit_in_a_step_is_a_2_and_ends_the_run() -> None:
    calls: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        journal = Journal("release", root=Path(tmp), run_id="r1")
        run = new_run(journal=journal)
        steps = [recorder(calls, "a", fail=SystemExit(0)), recorder(calls, "b")]
        assert _runner.run_steps(run, steps) == CANNOT_RUN
        doc = json.loads((Path(tmp) / "release.json").read_text())
    assert calls == ["run:a"]
    assert doc["status"] == CANNOT_RUN
    assert "COULD NOT RUN: SystemExit: 0" in output(run)


def test_keyboard_interrupt_in_a_step_undoes_and_is_a_2() -> None:
    undone: list[str] = []

    def run_(_r: Run) -> None:
        raise KeyboardInterrupt

    step = Step("deploy", run_, undo=lambda _r: undone.append("undo"))
    assert _runner.run_steps(new_run(), [step]) == CANNOT_RUN
    assert undone == ["undo"]


def test_wait_for_does_not_take_false_for_an_answer() -> None:
    clock, sleep, _ = fake_time()
    msg = raises(
        WaitExpiredError,
        lambda: _runner.wait_for(
            lambda: False,
            _runner.Wait("the checks", "https://example.org/pr/1", timeout=3, every=1),
            timer=(clock, sleep),
        ),
    )
    assert "the checks" in msg


def secret_steps() -> list[Step]:
    return [
        Step("lease", lambda _r: None, needs=("desk",)),
        Step("check", lambda _r: None),
        Step("merge", lambda _r: None, needs=("github",)),
    ]


def test_plan_names_each_step_and_its_credentials_up_to_until() -> None:
    assert _runner.plan("release", secret_steps(), None) == [
        "lease\tdesk",
        "check\t",
        "merge\tgithub",
    ]
    assert _runner.plan("release", secret_steps(), "check") == ["lease\tdesk", "check\t"]


def test_a_step_may_not_declare_what_its_command_may_not_have() -> None:
    steps = [Step("x", lambda _r: None, needs=("rt",))]
    assert "rt" in raises(CannotRunError, lambda: _runner.plan("release", steps, None))


def test_a_step_reads_only_the_credentials_it_declared() -> None:
    read: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "github").write_text("gh\n")
        (Path(tmp) / "desk").write_text("dk\n")

        def check(r: Run) -> None:
            r.credential("github")

        def merge(r: Run) -> None:
            read.append(r.credential("github"))

        steps = [Step("check", check), Step("merge", merge, needs=("github",))]
        run = new_run()
        run.secrets_root = Path(tmp)
        assert _runner.run_steps(run, steps, only="merge") == 0
        assert read == ["gh"]
        run = new_run()
        run.secrets_root = Path(tmp)
        assert _runner.run_steps(run, steps, only="check") == CANNOT_RUN
    assert "step check does not declare the github credential" in output(run)


def test_one_step_runs_alone_and_only_the_last_prints_the_result() -> None:
    calls: list[str] = []

    def last(r: Run) -> None:
        calls.append("run:b")
        r.result = {"version": "1.2.3"}

    steps = [recorder(calls, "a"), Step("b", last)]
    run = new_run()
    assert _runner.run_steps(run, steps, only="a") == 0
    assert calls == ["run:a"]
    run = new_run()
    assert _runner.run_steps(run, steps, only="b") == 0
    assert output(run).splitlines()[-1] == '{"version": "1.2.3"}'


def test_main_plans_or_runs_one_step_and_nothing_else() -> None:
    calls: list[str] = []
    steps = [recorder(calls, "a"), recorder(calls, "b")]
    p = _runner.parser("release", steps)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert _runner.main("release", ["--plan"], steps, p.parse_args(["--plan"])) == 0
    assert out.getvalue() == "a\t\nb\t\n"
    msg = raises(CannotRunError, lambda: _runner.main("release", [], steps, p.parse_args([])))
    assert "one step at a time" in msg
    argv = ["--step", "b", "--until", "b"]
    with contextlib.redirect_stdout(io.StringIO()):
        assert _runner.main("release", argv, steps, p.parse_args(argv)) == 0
    assert calls == ["run:b"]


def test_a_step_failure_resumes_with_the_persons_own_arguments() -> None:
    steps = [recorder([], "a", fail=RefusedError("no"))]
    argv = ["--step", "a", "--until", "a"]
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = _runner.main("release", argv, steps, _runner.parser("release", steps).parse_args(argv))
    assert rc == 1
    assert "  resume: sdlc release --until a" in out.getvalue()


def test_journal_carries_one_run_across_its_steps() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        Journal("release", root=root, run_id="r1").step("a", "done", 1.0)
        Journal("release", root=root, run_id="r1").step("b", "done", 2.0)
        doc = json.loads((root / "release.json").read_text())
        assert [s["step"] for s in doc["steps"]] == ["a", "b"]
        Journal("release", root=root, run_id="r2").step("a", "done", 1.0)
        doc = json.loads((root / "release.json").read_text())
        assert (doc["run"], [s["step"] for s in doc["steps"]]) == ("r2", ["a"])


def test_hosts_link_to_nothing_cannot_run() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        link = Path(tmp) / "hosts.toml"
        link.symlink_to(Path(tmp) / "nowhere")
        assert "link to nothing" in raises(CannotRunError, lambda: _hosts.load(link))


def with_module(main: Callable[[list[str]], object]) -> tuple[int, str, str]:
    """dispatch a fake lifecycle command whose main is `main`."""
    module = types.ModuleType("sdlc_jobs.life.fake")
    module.__dict__["main"] = main
    commands = life.COMMANDS
    life.COMMANDS = (*commands, "fake")
    sys.modules["sdlc_jobs.life.fake"] = module
    try:
        return run_dispatch(["life", "fake"])
    finally:
        life.COMMANDS = commands
        del sys.modules["sdlc_jobs.life.fake"]


def test_dispatch_maps_anything_foreign_to_a_2() -> None:
    def crash(_argv: list[str]) -> int:
        raise RuntimeError("boom")

    def exits(code: object) -> Callable[[list[str]], int]:
        def main(_argv: list[str]) -> int:
            raise SystemExit(code)

        return main

    rc, _, err = with_module(crash)
    assert (rc, "RuntimeError: boom" in err) == (CANNOT_RUN, True)
    assert with_module(lambda _a: 5)[0] == CANNOT_RUN
    assert with_module(lambda _a: 1)[0] == 1
    assert with_module(exits(0))[0] == 0  # argparse's --help
    assert with_module(exits(2))[0] == CANNOT_RUN
    assert with_module(exits(1))[0] == CANNOT_RUN
    assert with_module(exits("text"))[0] == CANNOT_RUN


def test_a_persons_arguments_cannot_pick_the_step() -> None:
    calls: list[str] = []
    steps = [recorder(calls, "check"), recorder(calls, "merge")]
    p = _runner.parser("release", steps)
    for extra in (["--step", "merge"], ["--step=merge"], ["--run", "x"], ["--plan"]):
        argv = ["--step", "check", "--run", "r1", *extra]
        msg = raises(
            CannotRunError, lambda a=argv: _runner.main("release", a, steps, p.parse_args(a))
        )
        assert "launcher's option" in msg, (extra, msg)
    # And argparse never takes an abbreviation for one.
    raises(SystemExit, lambda: p.parse_args(["--ste", "merge"]))
    assert calls == []


def test_a_journal_that_cannot_be_read_is_said_before_it_is_replaced() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "release.json").write_text("{not json")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            Journal("release", root=Path(tmp), run_id="r1")
        assert "could not be read" in err.getvalue()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            Journal("deploy", root=Path(tmp), run_id="r1")
        assert err.getvalue() == ""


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
