"""The step runner every lifecycle command is: a fixed list of idempotent steps.

Each step first asks whether its result already exists (the branch, the PR, the
merge, the tag, the deploy ticket) and goes on when it does, so running a
command again after it stopped is how it resumes, on this machine or another.
State is read back from the forge, never from a local file; the journal only
records what happened.

The exit contract is the gates' own:

    0   every step this credential may take succeeded, or --until stopped it
        on purpose after the step it names
    1   refused, or something was found: a guard said no, a check failed, a
        deploy was rolled back. The tree, the forge and the host are known.
    2   could not run: a missing credential, an API that refused, an ambiguous
        answer, a wait that ran out, an undo that itself failed

A wait that runs out is a 2, never a 0 or a 1: nothing was judged. A 1 never
hides a 2: when a step's undo fails after the step was refused, the command
exits 2 and the undo's failure is printed first. Anything a step raises that
is not a refusal, SystemExit and KeyboardInterrupt included, is a 2.

bin/sdlc runs a command one step at a time, each in a container of its own
with only the credentials that step declares: it asks `--plan` for the steps
and their credentials, then runs `--step <name>` for each in turn, stopping at
the first that does not exit 0. Nothing a step sets outlives its container,
so what a later step needs it reads back from the forge, as `done` does.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

from sdlc_jobs._core import CANNOT_RUN, CLEAN, FOUND, CannotRunError
from sdlc_jobs.life import CREDENTIALS, _secrets
from sdlc_jobs.life._journal import Journal
from sdlc_jobs.life._mounts import SECRETS


class RefusedError(Exception):
    """A guard said no, or a step found something: exit 1."""


class WaitExpiredError(CannotRunError):
    """A wait ran out. Nothing was judged, so it is a 2."""


_REF = re.compile(r"([A-Za-z0-9][A-Za-z0-9-]*)/([A-Za-z0-9._-]+)#([1-9][0-9]*)")


def parse_ref(text: str) -> tuple[str, int]:
    """`owner/repo#N` -> ("owner/repo", N), or a 2: --resume names a pull request exactly."""
    m = _REF.fullmatch(text)
    if not m:
        raise CannotRunError(f"--resume wants owner/repo#N, not {text!r}")
    return f"{m[1]}/{m[2]}", int(m[3])


@dataclass
class Run:
    """One run of a command's step: what it was asked, and what the step may read."""

    command: str
    argv: list[str]
    until: str | None = None
    resume: str | None = None
    # Set by a step once the work has a name another machine can resume from,
    # a pull request: the STOPPED message then prints `--resume <ref>`.
    resume_ref: str | None = None
    # Printed as the last line, one JSON object, when the command's last step
    # succeeded. That step builds it from the forge, not from earlier steps.
    result: dict[str, object] | None = None
    out: TextIO = field(default_factory=lambda: sys.stdout)
    journal: Journal | None = None
    secrets_root: Path = SECRETS
    # The step running, and the credentials it declared: the only ones it may read.
    current: str = ""
    declared: tuple[str, ...] = ()

    def say(self, line: str) -> None:
        print(line, file=self.out, flush=True)
        if self.journal is not None:
            self.journal.said(line)

    def credential(self, name: str) -> str:
        """The credential `name`, when the running step declared it; a 2 otherwise."""
        if name not in self.declared:
            raise CannotRunError(
                f"step {self.current} does not declare the {name} credential, so it has none"
            )
        return _secrets.credential(name, self.current, self.secrets_root)

    def stopped(self, step: str, failures: list[tuple[int, str]]) -> int:
        """Say where and why the run stopped, the worst first, and how to resume it."""
        # A 1 never hides a 2. Stable, so equals keep their order.
        head, *rest = sorted(failures, key=lambda f: -f[0])
        first, *more = head[1].splitlines() or [""]
        self.say(f"sdlc {self.command}: STOPPED at {step}: {first}")
        for line in more:
            self.say(f"  {line}")
        for _, msg in rest:
            for line in msg.splitlines():
                self.say(f"  after: {line}")
        self.say(f"  resume: {self.resume_line()}")
        return head[0]

    def resume_line(self) -> str:
        if self.resume_ref is None:
            words = ["sdlc", self.command, *self.argv]
        else:
            words = ["sdlc", self.command, "--resume", self.resume_ref]
            if self.until is not None:
                words += ["--until", self.until]
        return shlex.join(words)


@dataclass(frozen=True)
class Step:
    """One step: `done` asks whether its result exists, `run` makes it.

    A step with no `done` always runs. `undo`, when there is one, runs after
    this step's `run` failed, to put back what it changed (a deploy's
    rollback); never when only `done` failed, because then nothing was changed.
    Its own failure is the worse news. `needs` names the credentials the step
    reads, and the launcher mounts those and no others for it.
    """

    name: str
    run: Callable[[Run], None]
    done: Callable[[Run], bool] | None = None
    undo: Callable[[Run], None] | None = None
    needs: tuple[str, ...] = ()


@dataclass(frozen=True)
class Wait:
    """What a wait is for, where it looks, how long it gives it and how often it asks."""

    what: str
    url: str
    timeout: float
    every: float


def wait_for[T](
    probe: Callable[[], T | None],
    wait: Wait,
    timer: tuple[Callable[[], float], Callable[[float], None]] = (time.monotonic, time.sleep),
) -> T:
    """Ask `probe` until it answers, or a 2 that names the wait and where it looked.

    A probe that finds something wrong raises RefusedError itself; None is
    "not yet". `timer` is the clock and the sleep, which a test replaces.
    """
    clock, sleep = timer
    deadline = clock() + wait.timeout
    while True:
        got = probe()
        # False is "no" as much as None is "not yet": neither is an answer.
        if got is not None and got is not False:
            return got
        left = deadline - clock()
        if left <= 0:
            raise WaitExpiredError(
                f"waited {wait.timeout:.0f}s for {wait.what}, and it never came\n{wait.url}"
            )
        sleep(min(wait.every, left))


def _verdict(exc: BaseException) -> tuple[int, str]:
    """A refusal is a 1; anything else is a 2, naming an exception sdlc did not raise."""
    ours = isinstance(exc, (RefusedError, CannotRunError))
    text = str(exc) if ours else f"{type(exc).__name__}: {exc}"
    refused = isinstance(exc, RefusedError)
    return (FOUND, text) if refused else (CANNOT_RUN, f"COULD NOT RUN: {text}")


def _check(command: str, steps: list[Step], until: str | None) -> list[str]:
    names = [s.name for s in steps]
    if len(set(names)) != len(names):
        raise CannotRunError(f"{command} names a step twice: {names}")
    if until is not None and until not in names:
        raise CannotRunError(f"--until {until}: {command}'s steps are {', '.join(names)}")
    allowed = CREDENTIALS.get(command, ())
    for step in steps:
        extra = sorted(set(step.needs) - set(allowed))
        if extra:
            raise CannotRunError(
                f"step {step.name} declares credentials {command} may not have: {extra}"
            )
    return names


def plan(command: str, steps: list[Step], until: str | None) -> list[str]:
    """`step TAB credential,credential` for each step bin/sdlc is to run, in order."""
    names = _check(command, steps, until)
    last = names.index(until) + 1 if until is not None else len(names)
    return [f"{s.name}\t{','.join(s.needs)}" for s in steps[:last]]


def run_steps(run: Run, steps: list[Step], only: str | None = None) -> int:
    """Each step in order, or the step `only`, skipping the done; 0, 1 or 2."""
    names = _check(run.command, steps, run.until)
    if only is not None and only not in names:
        raise CannotRunError(f"{run.command} has no step {only}: {', '.join(names)}")
    status = CLEAN
    for step in [s for s in steps if only in (None, s.name)]:
        started = time.monotonic()
        outcome, failures = _attempt(run, step)
        if run.journal is not None:
            run.journal.step(step.name, outcome, time.monotonic() - started)
        if failures:
            status = run.stopped(step.name, failures)
            break
        if step.name == run.until:
            run.say(f"sdlc {run.command}: stopped after {step.name}, as --until asked")
            break
        if step.name == names[-1] and run.result is not None:
            run.say(json.dumps(run.result, sort_keys=True))
    if run.journal is not None:
        run.journal.finish(status)
    return status


def _attempt(run: Run, step: Step) -> tuple[str, list[tuple[int, str]]]:
    """The step's outcome and its failures, worst news included."""
    run.current, run.declared = step.name, step.needs
    try:
        if step.done is not None and step.done(run):
            run.say(f"== {step.name}: already done")
            return "skipped", []
    except BaseException as exc:  # an unjudged question is a 2; nothing ran, so no undo
        return "failed", [_verdict(exc)]
    run.say(f"== {step.name}")
    try:
        step.run(run)
    except BaseException as exc:  # SystemExit and KeyboardInterrupt too: never a crash
        failures = [_verdict(exc)]
        if step.undo is not None:
            try:
                step.undo(run)
            except BaseException as undo_exc:
                # Ahead of the step's own: of two 2s, the host the undo left is the news.
                failures.insert(0, _verdict(undo_exc))
        return "failed", failures
    return "done", []


def parser(command: str, steps: list[Step]) -> argparse.ArgumentParser:
    """The options every lifecycle command takes; a command adds its own.

    A usage error is argparse's exit 2, which is the contract's "could not run".
    `--plan`, `--step` and `--run` (the run's name, so its steps keep one
    journal) are the launcher's, never a person's.
    """
    # No abbreviations: `--ste` must never reach `--step`.
    p = argparse.ArgumentParser(prog=f"sdlc {command}", allow_abbrev=False)
    p.add_argument("--until", choices=[s.name for s in steps], help="stop, exit 0, after this step")
    p.add_argument(
        "--resume", metavar="OWNER/REPO#N", help="carry on with this pull request's work"
    )
    p.add_argument("--plan", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--step", choices=[s.name for s in steps], help=argparse.SUPPRESS)
    p.add_argument("--run", default="", help=argparse.SUPPRESS)
    return p


LAUNCHER_OPTIONS = ("--plan", "--step", "--run")


def _launcher_options(argv: list[str]) -> tuple[dict[str, str], list[str]]:
    """The launcher's leading `--step S --run R`, and the person's arguments after them.

    The person's own may name none of the launcher's options, in any spelling
    argparse would read as one: the step that runs is the one its credentials
    were mounted for, never one a later argument picks.
    """
    ours: dict[str, str] = {}
    asked = list(argv)
    while asked[:1] in (["--step"], ["--run"]) and len(asked) > 1 and asked[0] not in ours:
        ours[asked[0]] = asked[1]
        asked = asked[2:]
    for word in asked:
        if any(word == o or word.startswith(f"{o}=") for o in LAUNCHER_OPTIONS):
            raise CannotRunError(f"{word.split('=')[0]} is the launcher's option, never a person's")
    return ours, asked


def main(command: str, argv: list[str], steps: list[Step], args: argparse.Namespace) -> int:
    """`--plan`, or the one step `--step` names, for parsed `args`: a command's main."""
    if argv[:1] == ["--plan"]:  # how dispatch asks for the plan
        _launcher_options(argv[1:])
        for line in plan(command, steps, args.until):
            print(line)
        return CLEAN
    ours, asked = _launcher_options(argv)
    if args.step is None:
        raise CannotRunError(
            f"{command} runs one step at a time, each with its own credentials: "
            f"run it as `sdlc {command}`, which plans it and runs each step"
        )
    if ours.get("--step") != args.step:
        raise CannotRunError("the step to run is the launcher's first option, and only that")
    journal = Journal(command, run_id=ours.get("--run", ""))
    run = Run(command, asked, until=args.until, resume=args.resume, journal=journal)
    if args.resume is not None:
        parse_ref(args.resume)
        run.resume_ref = args.resume
    return run_steps(run, steps, only=args.step)
