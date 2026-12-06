"""Riding out a flaky network: try an idempotent call again, with backoff.

`sdlc release` runs on laptops on Wi-Fi, where a TLS handshake times out, a
socket answers nothing (HTTP 0) or GitHub or quay answers 502 now and then. A
call that only reads, or that is safe to repeat by design, is tried again on
those: five tries over about two minutes. A 4xx is the forge's answer, never
retried. When the tries run out the error says it was the network and that
running the command again is safe.

Only the standard library: release imports this, and it loads without json5.
"""

from __future__ import annotations

import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass

# The waits between tries: five tries, 110 seconds of waiting in all.
DELAYS = (5.0, 15.0, 30.0, 60.0)
# What a GitHub status says of the network: nothing came back, too many, or a 5xx.
_THROTTLED = 429
_SERVER = 500
# What skopeo and cosign say when the network, not the registry's answer, failed.
TRANSIENT_TEXT = re.compile(
    r"time(d)? ?out|tls|handshake|connection (reset|refused|closed)|broken pipe|\bEOF\b"
    r"|dial tcp|temporary failure|too many requests|bad gateway|service unavailable"
    r"|gateway time|internal server error|\b(429|500|502|503|504)\b",
    re.IGNORECASE,
)
SPENT = "a network failure, still failing after {tries} tries; running it again is safe"


@dataclass(frozen=True)
class Retry:
    """How long to wait between tries, and how; a suite passes a sleep that does not."""

    delays: tuple[float, ...] = DELAYS
    sleep: Callable[[float], None] = time.sleep

    @property
    def tries(self) -> int:
        return len(self.delays) + 1


def transient_status(status: int) -> bool:
    """HTTP 0 (no answer), 429 or a 5xx: the network's failure, worth another try."""
    return status in (0, _THROTTLED) or status >= _SERVER


def transient_text(text: str) -> bool:
    """Does a tool's stderr read as the network failing rather than the registry refusing?"""
    return bool(TRANSIENT_TEXT.search(text))


def attempt[T](call: Callable[[], T], transient: Callable[[Exception], bool], policy: Retry) -> T:
    """`call`, tried again after each transient failure until the policy's tries run out.

    Each failure says what failed. The last is raised as it was; the caller
    words what that means.
    """
    for wait in policy.delays:
        try:
            return call()
        except Exception as err:
            if not transient(err):
                raise
            print(f"{str(err)[:300]}; trying again in {wait:g}s", file=sys.stderr)
            policy.sleep(wait)
    return call()
