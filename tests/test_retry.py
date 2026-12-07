#!/usr/bin/env python3
"""A flaky network must not stop `sdlc release`: idempotent calls are tried again (a2454).

  - GitHub with a Retry tries a GET again on a TLS handshake timeout (HTTP 0)
    and on a 502, and returns the answer that finally came; a 404 is the
    forge's answer and is asked once
  - a write (the dispatch POST) is never tried again by the client
  - spent, the ApiError keeps its status and says it was the network and that
    running it again is safe
  - release's pinned merge is tried again on a 502, its skopeo inspect and
    cosign verify on a network failure; a verify that never reaches quay is a
    2, never "does not verify", and an unsigned image is still a refusal at once

Nothing touches the network: the opener and subprocess.run are fakes, and the
waits go to a fake sleep.

Run: python3 tests/test_retry.py
"""

from __future__ import annotations

import email.message
import io
import subprocess
import sys
import types
import urllib.error
from contextlib import redirect_stderr
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fake_github import FakeGitHub

from sdlc_jobs._core import FLEET_PUBLIC_KEY, CannotRunError
from sdlc_jobs._github import ApiError, GitHub, persist
from sdlc_jobs._retry import Retry, transient_status
from sdlc_jobs.life import release

TLS = urllib.error.URLError(TimeoutError("_ssl.c:1067: The handshake operation timed out"))
BAD_GATEWAY, TRIES, WAITED = 502, 5, 110.0
ONCE, TWICE, THRICE = 1, 2, 3


class Resp:
    def __init__(self, body: str) -> None:
        self.headers: dict[str, str] = {}
        self._body = body

    def __enter__(self) -> Resp:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body.encode()


def http(code: int) -> urllib.error.HTTPError:
    url = "https://api.github.com/x"
    return urllib.error.HTTPError(url, code, "err", email.message.Message(), io.BytesIO(b"nope"))


class Opener:
    """urlopen, answered from a queue and counted."""

    def __init__(self, *answers: Any) -> None:
        self.answers, self.methods = list(answers), []

    def __call__(self, req: Any, timeout: float | None = None) -> Resp:
        del timeout
        self.methods.append(req.get_method())
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def policy() -> tuple[Retry, list[float]]:
    waits: list[float] = []
    return Retry(sleep=waits.append), waits


def quiet(call: Any) -> Any:
    with redirect_stderr(io.StringIO()):
        return call()


def raised(call: Any) -> BaseException:
    try:
        quiet(call)
    except BaseException as err:
        return err
    raise AssertionError("nothing was raised")


def test_tls_timeout_is_retried() -> None:
    retry, waits = policy()
    opener = Opener(TLS, TLS, Resp('{"name": "main"}'))
    got = quiet(
        lambda: GitHub("t", opener=opener, retry=retry).request("GET", "/repos/o/r/branches/main")
    )
    assert got == {"name": "main"}
    assert opener.methods == ["GET"] * 3 and waits == [5.0, 15.0]


def test_502_is_retried() -> None:
    retry, waits = policy()
    opener = Opener(http(BAD_GATEWAY), Resp('{"id": 1}'))
    api = GitHub("t", opener=opener, retry=retry)
    assert quiet(lambda: api.request("GET", "/repos/o/r")) == {"id": 1}
    assert len(opener.methods) == TWICE and waits == [5.0]


def test_429_and_503_are_retried() -> None:
    retry, _ = policy()
    opener = Opener(http(429), http(503), Resp("[]"))
    assert quiet(lambda: GitHub("t", opener=opener, retry=retry).pages("/repos/o/r/tags")) == []
    assert len(opener.methods) == THRICE


def test_404_is_not_retried() -> None:
    for code in (404, 401, 403, 409, 422):
        retry, waits = policy()
        opener = Opener(http(code), Resp("{}"))
        api = GitHub("t", opener=opener, retry=retry)
        err = raised(lambda api=api: api.request("GET", "/repos/o/r"))
        assert isinstance(err, ApiError) and err.status == code, err
        assert len(opener.methods) == 1 and waits == []


def test_post_is_not_retried() -> None:
    retry, waits = policy()
    opener = Opener(http(BAD_GATEWAY), Resp("{}"))
    err = raised(lambda: GitHub("t", opener=opener, retry=retry).request("POST", "/dispatches", {}))
    assert isinstance(err, ApiError) and err.status == BAD_GATEWAY
    assert opener.methods == ["POST"] and waits == []


def test_without_a_retry_nothing_changes() -> None:
    opener = Opener(http(BAD_GATEWAY), Resp("{}"))
    err = raised(lambda: GitHub("t", opener=opener).request("GET", "/x"))
    assert isinstance(err, ApiError) and err.status == BAD_GATEWAY and len(opener.methods) == ONCE


def test_spent_says_network_and_safe() -> None:
    retry, waits = policy()
    opener = Opener(*[TLS] * TRIES)
    err = raised(lambda: GitHub("t", opener=opener, retry=retry).request("GET", "/repos/o/r"))
    assert isinstance(err, ApiError) and err.status == 0
    assert "network failure" in str(err) and "5 tries" in str(err) and "safe" in str(err)
    assert "handshake operation timed out" in str(err)
    assert len(opener.methods) == TRIES and sum(waits) == WAITED


def test_transient_status() -> None:
    assert all(transient_status(s) for s in (0, 429, 500, 502, 503, 504))
    assert not any(transient_status(s) for s in (200, 400, 401, 403, 404, 405, 409, 422))


def test_persist_retries_a_write_it_is_handed() -> None:
    retry, _ = policy()
    answers: list[Any] = [ApiError("PUT", "/m", 502, "bad gateway"), {"merged": True}]

    def put() -> Any:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    assert quiet(lambda: persist(put, "PUT", "/m", retry)) == {"merged": True}


def test_release_merge_rides_out_a_502() -> None:
    retry, _ = policy()
    calls = [0]

    def merge(_body: Any) -> Any:
        calls[0] += 1
        if calls[0] == 1:
            raise ApiError("PUT", "/merge", 502, "Server Error")
        return {"merged": True}

    api = FakeGitHub({("PUT", "/repos/o/r/pulls/7/merge"): merge})
    saved, release.RETRY = release.RETRY, retry
    try:
        path = "/repos/o/r/pulls/7/merge"
        quiet(lambda: persist(lambda: api.request("PUT", path, {}), "PUT", path, release.RETRY))
    finally:
        release.RETRY = saved
    assert calls[0] == TWICE


def tools(*answers: Any) -> tuple[Any, list[list[str]]]:
    """subprocess.run, answered from a queue: (rc, stderr) pairs or an exception."""
    queue, ran = list(answers), []

    def run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        ran.append(argv)
        answer = queue.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        rc, out, err = answer
        return subprocess.CompletedProcess(argv, rc, out, err)

    return run, ran


def with_tools(run: Any, call: Any) -> Any:
    retry, _ = policy()
    saved = release.RETRY, release.subprocess.run
    release.RETRY, release.subprocess.run = retry, run
    try:
        return call()
    finally:
        release.RETRY, release.subprocess.run = saved


def test_skopeo_rides_out_tls() -> None:
    run, ran = tools(
        (1, "", "pinging container registry quay.io: remote error: tls: internal error"),
        subprocess.TimeoutExpired(["skopeo"], 120),
        (0, "sha256:abc\n", ""),
    )
    got = quiet(lambda: with_tools(run, lambda: release.digest_of("quay.io/o/r:1.0.0")))
    assert got == "sha256:abc" and len(ran) == THRICE


def test_skopeo_not_found_is_asked_once() -> None:
    run, ran = tools((1, "", "reading manifest 9.9.9 in quay.io/o/r: manifest unknown"))
    assert with_tools(run, lambda: release.digest_of("quay.io/o/r:9.9.9")) is None
    assert len(ran) == 1


def test_verify_on_a_network_error_is_retried() -> None:
    run, ran = tools(
        (1, "", "Error: GET https://quay.io/v2/o/r/manifests/sha256-x.sig: 502 Bad Gateway"),
        (0, "", ""),
    )
    assert (
        quiet(
            lambda: with_tools(
                run, lambda: release.signed("quay.io/o/r@sha256:x", FLEET_PUBLIC_KEY)
            )
        )
        is True
    )
    assert len(ran) == TWICE


def test_unsigned_is_refused_at_once() -> None:
    run, ran = tools((1, "", "Error: no matching signatures: invalid signature"))
    assert (
        with_tools(run, lambda: release.signed("quay.io/o/r@sha256:x", FLEET_PUBLIC_KEY)) is False
    )
    assert len(ran) == 1


def test_verify_spent_is_a_2_not_unsigned() -> None:
    run, ran = tools(*[(1, "", "dial tcp: i/o timeout")] * TRIES)
    err = raised(
        lambda: with_tools(run, lambda: release.signed("quay.io/o/r@sha256:x", FLEET_PUBLIC_KEY))
    )
    assert isinstance(err, CannotRunError) and "network failure" in str(err) and "safe" in str(err)
    assert len(ran) == TRIES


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
