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
exits 2 and the undo's failure is printed first.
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
from typing import TextIO

from sdlc_jobs._core import CANNOT_RUN, CLEAN, FOUND, CannotRunError
from sdlc_jobs.life._journal import Journal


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
    """One run of a command: what it was asked, and what its steps pass on."""

    command: str
    argv: list[str]
    until: str | None = None
    resume: str | None = None
    # Set by a step once the work has a name another machine can resume from,
    # a pull request: the STOPPED message then prints `--resume <ref>`.
    resume_ref: str | None = None
    state: dict[str, object] = field(default_factory=dict)
    # Printed as the last line, one JSON object, when every step succeeded.
    result: dict[str, object] | None = None
    out: TextIO = field(default_factory=lambda: sys.stdout)
    journal: Journal | None = None

    def say(self, line: str) -> None:
        print(line, file=self.out, flush=True)
        if self.journal is not None:
            self.journal.said(line)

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
    this step failed, to put back what the step changed (a deploy's rollback).
    Its own failure is the worse news.
    """

    name: str
    run: Callable[[Run], None]
    done: Callable[[Run], bool] | None = None
    undo: Callable[[Run], None] | None = None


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
        if got is not None:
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


def run_steps(run: Run, steps: list[Step]) -> int:
    """Each step in order, skipping the done; the command's 0, 1 or 2."""
    names = [s.name for s in steps]
    if len(set(names)) != len(names):
        raise CannotRunError(f"{run.command} names a step twice: {names}")
    if run.until is not None and run.until not in names:
        raise CannotRunError(f"--until {run.until}: {run.command}'s steps are {', '.join(names)}")
    status = _run(run, steps)
    if run.journal is not None:
        run.journal.finish(status)
    return status


def _run(run: Run, steps: list[Step]) -> int:
    for step in steps:
        started = time.monotonic()
        failures: list[tuple[int, str]] = []
        try:
            if step.done is not None and step.done(run):
                run.say(f"== {step.name}: already done")
                outcome = "skipped"
            else:
                run.say(f"== {step.name}")
                step.run(run)
                outcome = "done"
        except Exception as exc:
            failures.append(_verdict(exc))
            if step.undo is not None:
                try:
                    step.undo(run)
                except Exception as undo_exc:
                    failures.append(_verdict(undo_exc))
            outcome = "failed"
        if run.journal is not None:
            run.journal.step(step.name, outcome, time.monotonic() - started)
        if failures:
            return _stopped(run, step.name, failures)
        if step.name == run.until:
            run.say(f"sdlc {run.command}: stopped after {step.name}, as --until asked")
            return CLEAN
    if run.result is not None:
        run.say(json.dumps(run.result, sort_keys=True))
    return CLEAN


def _stopped(run: Run, step: str, failures: list[tuple[int, str]]) -> int:
    # The worst first: a 1 never hides a 2. Stable, so equals keep their order.
    failures.sort(key=lambda f: -f[0])
    head, *rest = failures
    first, *more = head[1].splitlines() or [""]
    run.say(f"sdlc {run.command}: STOPPED at {step}: {first}")
    for line in more:
        run.say(f"  {line}")
    for _, msg in rest:
        for line in msg.splitlines():
            run.say(f"  after: {line}")
    run.say(f"  resume: {run.resume_line()}")
    return head[0]


def parser(command: str, steps: list[Step]) -> argparse.ArgumentParser:
    """The options every lifecycle command takes; a command adds its own.

    A usage error is argparse's exit 2, which is the contract's "could not run".
    """
    p = argparse.ArgumentParser(prog=f"sdlc {command}")
    p.add_argument("--until", choices=[s.name for s in steps], help="stop, exit 0, after this step")
    p.add_argument(
        "--resume", metavar="OWNER/REPO#N", help="carry on with this pull request's work"
    )
    return p


def main(command: str, argv: list[str], steps: list[Step], args: argparse.Namespace) -> int:
    """Run `steps` for parsed `args`, journalled: what a command's main returns."""
    run = Run(command, argv, until=args.until, resume=args.resume, journal=Journal(command))
    if args.resume is not None:
        parse_ref(args.resume)
        run.resume_ref = args.resume
    return run_steps(run, steps)
