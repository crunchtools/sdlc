#!/usr/bin/env python3
"""sdlc_jobs/life/openbao-token.sh, run end to end against faked host tools.

The script runs as `sh openbao-token.sh owner/name`, or as a forced command with
the repo in SSH_ORIGINAL_COMMAND, with a fake curl and a
fake openssl first on PATH. Each fake logs its argv and its stdin, so these
assert what was asked of OpenBao and GitHub, and where each secret travelled:

  - stdout is the token and nothing else; the token request names the one repo
    and the permissions `sdlc release` needs
  - no secret, and no JWT signature, is ever on an argv: the vault token and the
    bearer reach curl on stdin, the App key reaches openssl on stdin
  - every failure point exits 2 naming itself, with stdout empty
  - the script's temp directory is gone afterwards

Run: python3 tests/test_openbao_token.py   (needs sh and jq)
"""

from __future__ import annotations

import base64
import json
import os
import pty
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "sdlc_jobs" / "life" / "openbao-token.sh"
TOKEN = "ghs_FAKEFAKEFAKEFAKEFAKE1234"  # gatehouse: allow-secret
APP_KEY = "app-key-FAKE"
VAULT = "vault-FAKE"
ROLE_ID = "role-id-FAKE"
APPROLE_SID = "approle-sid-FAKE"
REFUSED = 2
SIGNATURE = b"FAKE-SIGNATURE-BYTES"

CURL = f'''#!{sys.executable}
import json, os, sys

argv = sys.argv[1:]
stdin = sys.stdin.read()
files = {{}}
for a in argv:
    if a.startswith("@") and a != "@-":
        files[a[1:]] = open(a[1:]).read()
url = argv[-1]
if url.endswith("/v1/auth/approle/login"):
    kind, body = "login", {{"auth": {{"client_token": "{VAULT}"}}}}  # gatehouse: allow-secret
elif url.endswith("/data/gloval/crunchtools"):
    keys = {{}} if os.environ.get("FAKE_KV_EMPTY") else {{"ASHIGARU_APP_KEY": "{APP_KEY}"}}
    kind, body = "kv", {{"data": {{"data": keys}}}}
elif url.endswith("/installation"):
    kind, body = "installation", {{"id": 42}}
elif url.endswith("/app/installations/42/access_tokens"):
    kind, body = "mint", {{"token": "{TOKEN}"}}  # gatehouse: allow-secret
else:
    kind, body = "other", {{}}
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(json.dumps({{"tool": "curl", "kind": kind, "argv": argv,
                          "stdin": stdin, "files": files}}) + "\\n")
if os.environ.get("FAKE_FAIL") == kind:
    sys.exit(22)
print(json.dumps(body))
'''

OPENSSL = f"""#!{sys.executable}
import base64, json, os, sys

argv = sys.argv[1:]
stdin = sys.stdin.buffer.read()
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(json.dumps({{"tool": "openssl", "kind": argv[0], "argv": argv,
                          "stdin": stdin.decode()}}) + "\\n")
if argv[0] == "base64":
    sys.stdout.write(base64.b64encode(stdin).decode())
elif argv[0] == "dgst":
    if os.environ.get("FAKE_FAIL") == "sign":
        sys.exit(1)
    if "-out" in argv:
        with open(argv[argv.index("-out") + 1], "wb") as out:
            out.write({SIGNATURE!r})
    else:
        sys.stdout.buffer.write({SIGNATURE!r})
else:
    sys.exit(1)
"""


@dataclass
class Run:
    rc: int
    stdout: str
    stderr: str
    leftover: list[str]
    log: list[dict] = field(default_factory=list)

    def calls(self, kind: str) -> list[dict]:
        return [e for e in self.log if e["kind"] == kind]

    def call(self, kind: str) -> dict:
        found = self.calls(kind)
        assert len(found) == 1, f"{kind} ran {len(found)} times"
        return found[0]


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def run(repo: str | None, *, stdout=subprocess.PIPE, **knobs: str) -> Run:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        bin_dir, creds, scratch = root / "bin", root / "creds", root / "tmp"
        for d in (bin_dir, creds, scratch):
            d.mkdir()
        for name, text in (("curl", CURL), ("openssl", OPENSSL)):
            (bin_dir / name).write_text(text)
            (bin_dir / name).chmod(0o755)
        (creds / "gloval-host.role_id").write_text(ROLE_ID + "\n")
        (creds / "gloval-host.secret_id").write_text(APPROLE_SID + "\n")
        envfile = root / "env"
        envfile.write_text(
            f"OPENBAO_CREDDIR={creds}\nOPENBAO_CA={root}/ca.pem\n"
            "OPENBAO_ADDR=https://bao.example\nOPENBAO_KVMOUNT=kv\n"
            "OPENBAO_PREFIX=gloval\n"
        )
        logfile = root / "log"
        env = {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "SDLC_OPENBAO_ENV": str(envfile),
            "SDLC_GITHUB_API": "https://api.example",
            "TMPDIR": str(scratch),
            "FAKE_LOG": str(logfile),
            **knobs,
        }
        proc = subprocess.run(
            ["/bin/sh", str(SCRIPT), *([] if repo is None else [repo])],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        log = []
        if logfile.exists():
            log = [json.loads(line) for line in logfile.read_text().splitlines()]
        left = [p.name for p in scratch.iterdir()]
        return Run(proc.returncode, proc.stdout or "", proc.stderr, left, log)


def test_success_prints_only_the_token() -> None:
    r = run("owner/name")
    assert r.rc == 0, r.stderr
    assert r.stdout == TOKEN + "\n"
    lookup = r.call("installation")
    assert lookup["argv"][-1] == "https://api.example/repos/owner/name/installation"
    mint = r.call("mint")
    assert mint["argv"][-1] == "https://api.example/app/installations/42/access_tokens"
    (body_path,) = mint["files"]
    body = json.loads(mint["files"][body_path])
    assert body["repositories"] == ["name"]
    assert body["permissions"] == {
        "actions": "write",
        "contents": "write",
        "pull_requests": "write",
        "checks": "read",
        "statuses": "read",
        "metadata": "read",
    }


def test_the_forced_command_reads_the_repo_from_ssh_original_command() -> None:
    r = run(None, SSH_ORIGINAL_COMMAND="owner/name")
    assert r.rc == 0, r.stderr
    assert r.stdout == TOKEN + "\n"
    assert r.call("installation")["argv"][-1].endswith("/repos/owner/name/installation")
    # Set, it is the only ask: an argument cannot widen it.
    r = run("owner/other", SSH_ORIGINAL_COMMAND="owner/name")
    assert r.call("installation")["argv"][-1].endswith("/repos/owner/name/installation")


def test_a_forced_command_asked_for_anything_but_a_repo_is_refused() -> None:
    for ask in ("", "sh -c id", "owner/name; id", "owner/name id", "'owner/name'", "-o/x"):
        r = run(None, SSH_ORIGINAL_COMMAND=ask)
        assert r.rc == REFUSED, (ask, r.stderr)
        assert r.stdout == "" and r.log == [], ask
        assert "not an owner/name" in r.stderr, ask


def test_secrets_never_reach_argv() -> None:
    r = run("owner/name")
    assert r.rc == 0, r.stderr
    jwt_sig = b64url(SIGNATURE)
    secrets = [APP_KEY, VAULT, ROLE_ID, APPROLE_SID, jwt_sig, "Bearer"]
    for entry in r.log:
        flat = "\0".join(entry["argv"])
        for secret in secrets:
            assert secret not in flat, f"{secret} on argv of {entry['tool']}"
    assert VAULT in r.call("kv")["stdin"]
    assert "X-Vault-Token" in r.call("kv")["stdin"]
    login = r.call("login")["stdin"]
    assert ROLE_ID in login and APPROLE_SID in login
    for kind in ("installation", "mint"):
        stdin = r.call(kind)["stdin"]
        assert stdin.startswith('header = "Authorization: Bearer ')
        assert stdin.rstrip().endswith(jwt_sig + '"')
    assert r.call("dgst")["stdin"].strip() == APP_KEY
    assert jwt_sig not in r.stdout and APP_KEY not in r.stdout


def test_terminal_stdout_is_refused() -> None:
    master, slave = pty.openpty()
    try:
        r = run("owner/name", stdout=slave)
    finally:
        os.close(master)
        os.close(slave)
    assert r.rc == REFUSED
    assert "stdout is a terminal" in r.stderr
    assert r.log == []


def test_bad_repo_arguments_are_refused() -> None:
    for bad in ["", "name", "a/b/c", "-x/y", "a/..", "a/b c", "a/b;rm"]:
        r = run(bad)
        assert r.rc == REFUSED, bad
        assert "not an owner/name" in r.stderr, bad
        assert r.stdout == "", bad
        assert r.log == [], bad


def test_each_failure_names_itself() -> None:
    cases = [
        ({"FAKE_FAIL": "login"}, "AppRole login failed"),
        ({"FAKE_FAIL": "kv"}, "holds no ASHIGARU_APP_KEY"),
        ({"FAKE_KV_EMPTY": "1"}, "holds no ASHIGARU_APP_KEY"),
        ({"FAKE_FAIL": "installation"}, "not installed on owner/name"),
        ({"FAKE_FAIL": "mint"}, "would not mint"),
    ]
    for knobs, message in cases:
        r = run("owner/name", **knobs)
        assert r.rc == REFUSED, knobs
        assert message in r.stderr, (knobs, r.stderr)
        assert r.stdout == "", knobs
        assert TOKEN not in r.stderr, knobs


def test_signing_failure_is_refused() -> None:
    # Fails today: the pipeline's status is tr's, so openssl's failure is lost.
    r = run("owner/name", FAKE_FAIL="sign")
    assert r.rc == REFUSED, r.stdout
    assert "did not sign" in r.stderr
    assert r.stdout == ""


def test_failure_stops_before_later_calls() -> None:
    r = run("owner/name", FAKE_FAIL="login")
    assert [e["kind"] for e in r.log] == ["login"]
    r = run("owner/name", FAKE_FAIL="installation")
    assert not r.calls("mint")


def test_temp_dir_is_removed() -> None:
    for knobs in ({}, {"FAKE_FAIL": "installation"}, {"FAKE_FAIL": "mint"}):
        r = run("owner/name", **knobs)
        assert r.log, knobs
        assert r.leftover == [], knobs


def main() -> int:
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
            except Exception as exc:
                failed += 1
                print(f"FAIL {name}: {type(exc).__name__}: {exc}")
            else:
                print(f"ok   {name}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
