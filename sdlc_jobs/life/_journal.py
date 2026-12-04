"""What a lifecycle command did on this machine: `<git-dir>/sdlc/life/<command>.json`.

bin/sdlc mounts that directory at _mounts.JOURNAL. Like `last-push.json`, it
records timings and what was printed, for whoever asks what the last run cost;
it is never read back to decide anything, because a command's state is the
forge's. So a journal that cannot be written warns and changes no verdict.
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path

from sdlc_jobs.life._mounts import JOURNAL


class Journal:
    """One run of a command, across the containers its steps run in.

    bin/sdlc names the run (`--run`); a step of the same run carries on
    the record its earlier steps wrote, and another run starts a new one.
    """

    def __init__(
        self,
        command: str,
        root: Path = JOURNAL,
        clock: Callable[[], float] = time.time,
        run_id: str = "",
    ) -> None:
        self.path = root / f"{command}.json" if root.is_dir() else None
        self.clock = clock
        self.command = command
        self.run_id = run_id
        self.started = clock()
        self.steps: list[dict[str, object]] = []
        self.printed: list[str] = []
        self.end: dict[str, object] = {}
        self._carry_on()
        self._write()

    def _carry_on(self) -> None:
        if self.path is None or not self.run_id:
            return
        try:
            doc = json.loads(self.path.read_text())
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            print(
                f"sdlc: the journal at {self.path} could not be read ({exc}); "
                f"this run starts a new one",
                file=sys.stderr,
            )
            return
        if isinstance(doc, dict) and doc.get("run") == self.run_id:
            started, steps, printed = doc.get("started"), doc.get("steps"), doc.get("printed")
            if isinstance(started, (int, float)):
                self.started = started
            if isinstance(steps, list):
                self.steps = steps
            if isinstance(printed, list):
                self.printed = [str(line) for line in printed]

    def said(self, line: str) -> None:
        self.printed.append(line)

    def step(self, name: str, outcome: str, seconds: float) -> None:
        self.steps.append({"step": name, "outcome": outcome, "seconds": round(seconds, 3)})
        self._write()

    def finish(self, status: int) -> None:
        self.end = {"finished": self.clock(), "status": status}
        self._write()

    def _write(self) -> None:
        if self.path is None:
            return
        doc = {
            "command": self.command,
            "run": self.run_id,
            "started": self.started,
            "steps": self.steps,
            "printed": self.printed,
            **self.end,
        }
        part = self.path.with_suffix(".json.part")
        try:
            part.write_text(json.dumps(doc, indent=2) + "\n")
            os.replace(part, self.path)
        except OSError as exc:
            print(
                f"sdlc: the journal at {self.path} was not written ({exc}); nothing else changes",
                file=sys.stderr,
            )
            self.path = None
