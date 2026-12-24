#!/usr/bin/env python3
"""pip-audit's `exceptions`: one advisory, a reason, an expiry, and only while unfixed.

An advisory with no fixed release turned every pull request in a repo red until
upstream shipped (pillow, GHSA-rr9w-vmjp-9cg9 in trentina, a2648). These pin the
exception that lets a repo accept one such advisory, and every way it stops
applying: expired, stale, a fix now listed. A finding with no entry behaves as
it always did, and the weekly alert counts a broken entry as a finding.

Run: tests/test_pip_audit_exceptions.py   (needs the image's python3 and PyYAML)
"""

from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sdlc_jobs import _audit_alert as alert

# Loaded by path, as in test_pip_audit_resilience.py: `sdlc` has no .py extension.
_SPEC = importlib.util.spec_from_loader(
    "sdlc_under_test",
    importlib.machinery.SourceFileLoader(
        "sdlc_under_test", str(Path(__file__).resolve().parent.parent / "sdlc")
    ),
)
assert _SPEC is not None and _SPEC.loader is not None
_SDLC = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_SDLC)

TODAY = date(2026, 12, 23)
SOON = TODAY + timedelta(days=30)
# What uv.lock pinned at the base: both packages, at the versions now installed.
AT_BASE = {("pillow", "13.0.0"), ("requests", "2.32.3")}
REAL_RUN = _SDLC.run
REAL_BASE_LOCKED = _SDLC.pip_audit_base_locked

LOCK = """\
version = 1

[[package]]
name = "pillow"
version = "13.0.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "requests"
version = "2.32.3"
source = { registry = "https://pypi.org/simple" }
"""

PILLOW_ADVISORY = {
    "id": "PYSEC-2026-1",
    "aliases": ["CVE-2026-137940", "GHSA-rr9w-vmjp-9cg9"],
    "fix_versions": [],
    "description": "x",
}
PILLOW = {"name": "pillow", "version": "13.0.0", "vulns": [PILLOW_ADVISORY]}
PILLOW_FIXED = {
    "name": "pillow",
    "version": "13.0.0",
    "vulns": [{**PILLOW_ADVISORY, "fix_versions": ["13.0.1"]}],
}
REQUESTS = {
    "name": "requests",
    "version": "2.32.3",
    "vulns": [{"id": "GHSA-9hjg-9r4m-mvj7", "aliases": [], "fix_versions": ["2.32.4"]}],
}
REQUESTS_CLEAN = {"name": "requests", "version": "2.32.3", "vulns": []}
PILLOW_CLEAN = {"name": "pillow", "version": "13.0.0", "vulns": []}

FOUND_LINE = "Found 1 known vulnerability in 1 package\n"
FOUND_TWO = "Found 2 known vulnerabilities in 2 packages\n"
NONE_LINE = "No known vulnerabilities found\n"


def entry(**over: object) -> dict:
    base = {
        "package": "pillow",
        "id": "GHSA-rr9w-vmjp-9cg9",
        "reason": "No fixed release; we never decode untrusted images.",
        "expires": SOON,
    }
    return {**base, **over}


def check(ok: bool, what: str) -> bool:
    print(f"{'ok  ' if ok else 'FAIL'} {what}")
    return ok


def parsed(s: dict) -> list[dict] | str:
    try:
        return _SDLC.pip_audit_exceptions(s, TODAY)
    except _SDLC.CannotRunError:
        return "cannot"


class Gate:
    """Stand in for uv, the project and the clock; pip-audit answers with a report."""

    def __init__(self, project: Path, rc: int, out: str, deps: list[dict]) -> None:
        self.calls: list[list[str]] = []
        self.rc, self.out, self.deps = rc, out, deps
        _SDLC.need_project = lambda: None
        venv = project / "venv"
        site = venv / "lib" / "python3.14" / "site-packages"
        for dist in ("pillow-13.0.0", "requests-2.32.3"):
            (site / f"{dist}.dist-info").mkdir(parents=True, exist_ok=True)
        _SDLC.project_env = lambda: {"UV_PROJECT_ENVIRONMENT": str(venv)}
        _SDLC.sync_project = lambda _env: None
        _SDLC.project_dir = lambda: project
        _SDLC.run = self.run
        _SDLC.time.sleep = lambda _s: None
        _SDLC.audit_today = lambda: TODAY
        _SDLC.pip_audit_base_locked = lambda: self.at_base
        self.at_base = AT_BASE
        _SDLC.BAKED["pip-audit"] = "2.9.0"

    def run(self, cmd: list[str], **_: object) -> tuple[int, str]:
        self.calls.append(cmd)
        if "--output" in cmd:
            out = Path(cmd[cmd.index("--output") + 1])
            out.write_text(json.dumps({"dependencies": self.deps}), encoding="utf-8")
        return self.rc, self.out


def gate(
    project: Path, said: tuple[int, str], deps: list[dict], s: dict, *, report: bool = False
) -> tuple[int | str, str, Gate]:
    """t_pip_audit(s) against a pip-audit that answers `said` (rc, out) and writes `deps`."""
    g = Gate(project, *said, deps)
    saved = os.environ.pop("SDLC_ARGS", None)
    if report:
        os.environ["SDLC_ARGS"] = "--report"
    printed = io.StringIO()
    try:
        with contextlib.redirect_stdout(printed):
            got: int | str = _SDLC.t_pip_audit(s)
    except _SDLC.CannotRunError:
        got = "cannot"
    finally:
        os.environ.pop("SDLC_ARGS", None)
        if saved is not None:
            os.environ["SDLC_ARGS"] = saved
    return got, printed.getvalue(), g


def report_line(text: str) -> dict:
    lines = [ln for ln in text.splitlines() if ln.startswith(_SDLC.AUDIT_REPORT)]
    return json.loads(lines[-1].removeprefix(_SDLC.AUDIT_REPORT)) if lines else {}


def shape() -> bool:
    """A malformed entry is a 2 before pip-audit runs: the gate cannot judge with it."""
    ok = True
    ok &= check(parsed({}) == [], "no table: no exceptions")
    ok &= check(parsed({"exceptions": []}) == [], "an empty list: no exceptions")
    got = parsed({"exceptions": [entry()]})
    ok &= check(
        isinstance(got, list) and got[0]["package"] == "pillow" and got[0]["expires"] == SOON,
        "a well-formed entry reads back",
    )
    for what, s in {
        "a missing reason": {"exceptions": [{k: v for k, v in entry().items() if k != "reason"}]},
        "a blank reason": {"exceptions": [entry(reason="   ")]},
        "a missing expiry": {"exceptions": [{k: v for k, v in entry().items() if k != "expires"}]},
        "an expiry as a string": {"exceptions": [entry(expires="2027-01-01")]},
        "an expiry with a time": {"exceptions": [entry(expires=datetime(2027, 1, 1, tzinfo=UTC))]},
        "an expiry 91 days out": {"exceptions": [entry(expires=TODAY + timedelta(days=91))]},
        "a wildcard package": {"exceptions": [entry(package="*")]},
        "a glob package": {"exceptions": [entry(package="pil*")]},
        "a wildcard id": {"exceptions": [entry(id="*")]},
        "an id that is not CVE, GHSA or PYSEC": {"exceptions": [entry(id="pillow")]},
        "an unknown key in an entry": {"exceptions": [entry(scope="all")]},
        "an entry that is not a table": {"exceptions": ["pillow"]},
        "exceptions that is not a list": {"exceptions": entry()},
        "the same advisory twice": {"exceptions": [entry(), entry(id="GHSA-RR9W-VMJP-9CG9")]},
        "an unknown setting beside exceptions": {"exceptions": [], "ignore": ["GHSA-x"]},
    }.items():
        ok &= check(parsed(s) == "cannot", f"{what} is COULD NOT RUN")
    ok &= check(
        isinstance(parsed({"exceptions": [entry(expires=TODAY + timedelta(days=90))]}), list),
        "an expiry exactly 90 days out is allowed",
    )
    ok &= check(
        isinstance(parsed({"exceptions": [entry(expires=TODAY - timedelta(days=1))]}), list),
        "a past expiry is well-formed: the gate fails it as a finding, not as a 2",
    )
    with tempfile.TemporaryDirectory() as tmp:
        project = Path(tmp)
        (project / "uv.lock").write_text(LOCK, encoding="utf-8")
        got, _out, g = gate(project, (1, FOUND_LINE), [PILLOW], {"exceptions": [entry(reason="")]})
        ok &= check(
            got == "cannot" and not g.calls, "a missing reason stops the gate before pip-audit runs"
        )
    return ok


def judged() -> bool:
    """The rules themselves, on a report: applied, expired, fixed, stale, alias, untouched."""
    ok = True
    one = _SDLC.pip_audit_exceptions({"exceptions": [entry()]}, TODAY)
    kept, applied, problems = _SDLC.judge_exceptions([PILLOW, REQUESTS_CLEAN], one, TODAY, AT_BASE)
    ok &= check(
        kept[0]["vulns"] == [] and len(applied) == 1 and not problems,
        "applied: an unfixed, unexpired match leaves the report",
    )
    ok &= check(
        "pillow 13.0.0" in applied[0] and "No fixed release" in applied[0],
        "an applied exception names the finding and its reason",
    )
    for alias in ("CVE-2026-137940", "cve-2026-137940", "GHSA-rr9w-vmjp-9cg9", "PYSEC-2026-1"):
        mine = _SDLC.pip_audit_exceptions({"exceptions": [entry(id=alias)]}, TODAY)
        kept, applied, problems = _SDLC.judge_exceptions([PILLOW], mine, TODAY, AT_BASE)
        ok &= check(
            kept[0]["vulns"] == [] and bool(applied) and not problems,
            f"alias match: {alias} matches the advisory by id or alias",
        )
    other = _SDLC.pip_audit_exceptions({"exceptions": [entry(package="Pillow")]}, TODAY)
    kept, applied, _p = _SDLC.judge_exceptions([PILLOW], other, TODAY, AT_BASE)
    ok &= check(
        kept[0]["vulns"] == [] and bool(applied),
        "the package name matches as PEP 503 normalises it",
    )

    wrong_pkg = _SDLC.pip_audit_exceptions({"exceptions": [entry(package="requests")]}, TODAY)
    kept, applied, problems = _SDLC.judge_exceptions(
        [PILLOW, REQUESTS_CLEAN], wrong_pkg, TODAY, AT_BASE
    )
    ok &= check(
        kept[0]["vulns"] == PILLOW["vulns"] and not applied and len(problems) == 1,
        "an id under the wrong package matches nothing: the finding stays, the entry is stale",
    )

    old = [{**one[0], "expires": TODAY - timedelta(days=1)}]
    kept, applied, problems = _SDLC.judge_exceptions([PILLOW], old, TODAY, AT_BASE)
    ok &= check(
        kept[0]["vulns"] == PILLOW["vulns"] and not applied and "expired" in problems[0],
        "expired: the finding stays and the entry is a problem",
    )
    kept, applied, problems = _SDLC.judge_exceptions(
        [PILLOW], [{**one[0], "expires": TODAY}], TODAY, AT_BASE
    )
    ok &= check(not problems and bool(applied), "an entry still applies on its expiry day")

    kept, applied, problems = _SDLC.judge_exceptions([PILLOW_FIXED], one, TODAY, AT_BASE)
    ok &= check(
        kept[0]["vulns"] == PILLOW_FIXED["vulns"] and not applied and "13.0.1" in problems[0],
        "fix now available: the finding stays and the entry says to upgrade",
    )

    kept, applied, problems = _SDLC.judge_exceptions([PILLOW_CLEAN], one, TODAY, AT_BASE)
    ok &= check(
        not applied and "stale" in problems[0],
        "stale: an entry that matches no finding is a problem",
    )

    kept, applied, problems = _SDLC.judge_exceptions([PILLOW, REQUESTS], one, TODAY, AT_BASE)
    ok &= check(
        kept[1]["vulns"] == REQUESTS["vulns"] and kept[0]["vulns"] == [] and not problems,
        "unexcepted: a finding with no entry stays in the report beside an applied one",
    )

    for what, base in {
        "a new package": {("requests", "2.32.3")},
        "a changed version": {("pillow", "12.2.0"), ("requests", "2.32.3")},
        "a base with no uv.lock": set(),
    }.items():
        kept, applied, problems = _SDLC.judge_exceptions([PILLOW], one, TODAY, base)
        ok &= check(
            kept[0]["vulns"] == PILLOW["vulns"]
            and not applied
            and "brings in pillow 13.0.0" in problems[0],
            f"{what}: the change brings the finding in, so it stays and fails",
        )
    both = {("pillow", "12.2.0"), ("pillow", "13.0.0")}
    kept, applied, problems = _SDLC.judge_exceptions([PILLOW], one, TODAY, both)
    ok &= check(
        kept[0]["vulns"] == [] and bool(applied) and not problems,
        "present at the base among several locked versions: it applies",
    )
    upper = [{**PILLOW, "name": "Pillow"}]
    kept, applied, _p = _SDLC.judge_exceptions(upper, one, TODAY, {("pillow", "13.0.0")})
    ok &= check(bool(applied), "the base lookup compares names normalised")
    return ok


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def env_base(diff: str | None, default: str | None) -> dict[str, str | None]:
    """Set SDLC_DIFF_BASE and SDLC_DEFAULT_BRANCH (None unsets); return what was there."""
    saved = {k: os.environ.pop(k, None) for k in ("SDLC_DIFF_BASE", "SDLC_DEFAULT_BRANCH")}
    for key, value in (("SDLC_DIFF_BASE", diff), ("SDLC_DEFAULT_BRANCH", default)):
        if value is not None:
            os.environ[key] = value
    return saved


def based() -> bool:
    """The base, read from git as CI and a laptop present it."""
    ok = True
    _SDLC.run = REAL_RUN
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp)
        git(repo, "init", "-q", "-b", "main")
        (repo / "README").write_text("x\n", encoding="utf-8")
        git(repo, "add", "README")
        git(repo, "commit", "-q", "-m", "no lock yet")
        bare = git(repo, "rev-parse", "HEAD")
        lock = LOCK + '\n[[package]]\nname = "Foo_Bar"\nversion = "1.0"\n'
        lock += '\n[[package]]\nname = "foo-bar"\nversion = "2.0"\n'
        (repo / "uv.lock").write_text(lock, encoding="utf-8")
        git(repo, "add", "uv.lock")
        git(repo, "commit", "-q", "-m", "lock")
        head = git(repo, "rev-parse", "HEAD")
        _SDLC.project_dir = lambda: repo
        _SDLC.REPO = repo

        def read(base: str) -> set | str:
            try:
                return _SDLC.locked_at_base(base)
            except _SDLC.CannotRunError:
                return "cannot"

        got = read(head)
        ok &= check(
            isinstance(got, set)
            and ("pillow", "13.0.0") in got
            and {("foo-bar", "1.0"), ("foo-bar", "2.0")} <= got,
            "present at base: every locked package, normalised, every version",
        )
        ok &= check(
            read(bare) == set(), "a base with no uv.lock locks nothing: every package is new"
        )
        ok &= check(read(_SDLC.EMPTY_TREES[0]) == set(), "the empty tree locks nothing")
        ok &= check(read("ab" * 20) == "cannot", "unreadable base: a commit not in history is a 2")

        (repo / "uv.lock").write_text("[[package]\nname = ", encoding="utf-8")
        git(repo, "add", "uv.lock")
        git(repo, "commit", "-q", "-m", "broken lock")
        broken = git(repo, "rev-parse", "HEAD")
        ok &= check(read(broken) == "cannot", "a malformed uv.lock at the base is a 2, not a pass")
        git(repo, "reset", "-q", "--hard", head)

        sub_dir = repo / "svc"
        sub_dir.mkdir()
        (sub_dir / "uv.lock").write_text(LOCK, encoding="utf-8")
        git(repo, "add", "svc/uv.lock")
        git(repo, "commit", "-q", "-m", "svc lock")
        _SDLC.project_dir = lambda: sub_dir
        got = read(git(repo, "rev-parse", "HEAD"))
        ok &= check(
            isinstance(got, set) and ("pillow", "13.0.0") in got,
            "a [tool.sdlc] project in a subdirectory reads its own uv.lock at the base",
        )
        _SDLC.project_dir = lambda: repo

        ok &= named_bases(head)
    return ok


def gated() -> bool:
    """Through t_pip_audit: the verdict, what it prints, and the report it hands on."""
    ok = True
    with tempfile.TemporaryDirectory() as tmp:
        project = Path(tmp)
        (project / "uv.lock").write_text(LOCK, encoding="utf-8")
        s = {"exceptions": [entry()]}

        got, out, g = gate(project, (1, FOUND_LINE), [PILLOW, REQUESTS_CLEAN], s)
        ok &= check(got == 0, "applied: the only finding excepted is a pass")
        ok &= check("--output" in g.calls[0], "with exceptions, pip-audit writes a JSON report")
        ok &= check(
            "exceptions applied:" in out and "GHSA-rr9w-vmjp-9cg9" in out,
            "every run prints the exceptions it applied",
        )

        got, out, _g = gate(project, (1, FOUND_TWO), [PILLOW, REQUESTS], s)
        ok &= check(
            got == 1 and "GHSA-9hjg-9r4m-mvj7" in out and "not covered by an exception" in out,
            "unexcepted: another finding still fails, and is printed",
        )

        got, out, _g = gate(project, (1, FOUND_LINE), [PILLOW_FIXED, REQUESTS_CLEAN], s)
        ok &= check(got == 1 and "13.0.1" in out, "fix now available: the gate fails")

        expired = {"exceptions": [entry(expires=TODAY - timedelta(days=1))]}
        got, out, _g = gate(project, (1, FOUND_LINE), [PILLOW, REQUESTS_CLEAN], expired)
        ok &= check(got == 1 and "expired" in out, "expired: the gate fails")

        got, out, _g = gate(project, (0, NONE_LINE), [PILLOW_CLEAN, REQUESTS_CLEAN], s)
        ok &= check(got == 1 and "stale" in out, "stale: a clean audit with a leftover entry fails")
        ok &= check("exceptions applied: none" in out, "a run that applied none says so")

        got, out, g = gate(project, (1, FOUND_LINE), [PILLOW, REQUESTS_CLEAN], {})
        ok &= check(
            got == 1 and "--output" not in g.calls[0] and "exceptions applied" not in out,
            "no exceptions: the run and its verdict are exactly as before",
        )

        got, out, _g = gate(project, (1, FOUND_LINE), [PILLOW, REQUESTS_CLEAN], s, report=True)
        doc = report_line(out)
        ok &= check(
            got == 0
            and doc.get("dependencies") == [{**PILLOW, "vulns": []}, REQUESTS_CLEAN]
            and len(doc.get("exceptions", {}).get("applied", [])) == 1
            and doc["exceptions"]["problems"] == [],
            "--report: the scheduled audit's report carries the excepted advisory out",
        )

        got, out, _g = gate(project, (0, NONE_LINE), [PILLOW_CLEAN, REQUESTS_CLEAN], s, report=True)
        doc = report_line(out)
        ok &= check(
            got == 1 and "stale" in doc.get("exceptions", {}).get("problems", [""])[0],
            "--report: a stale entry reaches the scheduled audit as a problem",
        )

        got, out, _g = gate(project, (1, FOUND_LINE), [PILLOW, REQUESTS_CLEAN], {}, report=True)
        ok &= check(
            got == 1 and report_line(out) == {"dependencies": [PILLOW, REQUESTS_CLEAN]},
            "--report with no exceptions: the report line is unchanged",
        )

        attempts = len(_SDLC.PIP_AUDIT_BACKOFF) + 1
        timeout = "requests.exceptions.ReadTimeout: HTTPSConnectionPool(host='pypi.org')\n"
        got, _out, g = gate(project, (1, timeout), [], s)
        ok &= check(
            got == "cannot" and len(g.calls) == attempts,
            "a network failure with exceptions is still retried, then COULD NOT RUN",
        )
    return ok


def named_bases(head: str) -> bool:
    """Where the base comes from: CI's SDLC_DIFF_BASE, or the default branch's merge base."""
    ok = True
    for what, diff, default, want in (
        ("default branch: the base is HEAD", None, "main", "applies"),
        ("CI's named base", head, None, "applies"),
        ("unreadable base: CI names a commit it never fetched", "cd" * 20, None, "cannot"),
        ("no base at all", None, None, "cannot"),
    ):
        saved = env_base(diff, default)
        try:
            try:
                locked = REAL_BASE_LOCKED()
                verdict = "applies" if ("pillow", "13.0.0") in locked else "new"
            except _SDLC.CannotRunError:
                verdict = "cannot"
        finally:
            env_base(saved["SDLC_DIFF_BASE"], saved["SDLC_DEFAULT_BRANCH"])
        ok &= check(verdict == want, f"{what}: {want}")
    return ok


def alerted() -> bool:
    """The weekly alert follows the gate: a broken entry alerts like a finding."""
    ok = True
    stale = "pillow GHSA-rr9w-vmjp-9cg9: stale, it matches no finding in this audit; remove it"
    report = {
        "dependencies": [PILLOW_CLEAN],
        "exceptions": {"applied": [], "problems": [stale]},
    }
    found, wrong = alert.vulnerable(report), alert.problems(report)
    ok &= check(not found and wrong == [stale], "a stale entry reaches the alert as a problem")
    ok &= check(
        alert.plan("schedule", found, [], wrong) == [("create", None)], "a problem opens the alert"
    )
    ok &= check(
        alert.plan("pull_request", found, [], wrong) == [("fail", None)],
        "a problem fails a pull request",
    )
    ok &= check(
        alert.plan("schedule", [], [{"number": 7}], []) == [("close", 7)],
        "no finding and no problem still closes the alert",
    )
    ok &= check(
        stale in alert.body(found, "https://run", wrong), "the alert body lists the problem"
    )
    ok &= check(
        alert.problems({"dependencies": []}) == [],
        "a report from before exceptions has no problems",
    )
    excepted = {
        "dependencies": [{**PILLOW, "vulns": []}],
        "exceptions": {"applied": ["x"], "problems": []},
    }
    ok &= check(
        alert.plan("schedule", alert.vulnerable(excepted), [], alert.problems(excepted)) == [],
        "an applied exception keeps the alert shut",
    )
    return ok


def main() -> int:
    ok = shape()
    ok &= judged()
    ok &= gated()
    ok &= based()
    ok &= alerted()
    print("pip-audit exceptions PASSED" if ok else "pip-audit exceptions FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
