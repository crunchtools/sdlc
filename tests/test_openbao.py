#!/usr/bin/env python3
"""The github credential an [openbao] host mints (sdlc_jobs/life/_openbao.py), and what reads it.

Pins the hosts file's [openbao] table and its refusals, that a release step is
handed the openbao key only when OpenBao mints github and never the deploy key,
that the host is asked for the repo alone (its forced command does the rest),
that `release.connect` asks the OpenBao host for the clone's own repo and never
reads a github file, that the token is minted once per step and revoked at its
end, that a wait past the token's hour renews it rather than dying on a 401
(Renewing), that a host that mints nothing is a 2 naming its own last line and never
its stdout, and that bin/sdlc's own check knows every credential the image may
name. The host is a fake shell; nothing reaches ssh or the network.

Run: tests/test_openbao.py   (needs python3 only)
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sdlc_jobs import life
from sdlc_jobs._core import CannotRunError
from sdlc_jobs._github import ApiError, GitHub
from sdlc_jobs.life import _hosts, _openbao, _runner, release

TOKEN = "ghs_" + "F" * 36  # gatehouse: allow-secret
HOSTKEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExample"
# What mint would leave to atexit: recorded, so no test revokes over the network.
NO_EXIT: list[object] = []
VAULT = f'[host.vault]\nssh = "root@vault.example.org"\nsrv = "/srv"\nhostkey = "{HOSTKEY}"\n'


def on_exit(*args: object) -> None:
    NO_EXIT.append(args)


def raises(exc_type: type[BaseException], fn: Callable[[], object]) -> str:
    try:
        fn()
    except exc_type as exc:
        return str(exc)
    raise AssertionError(f"{exc_type.__name__} was not raised")


def load(text: str) -> _hosts.Hosts:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "hosts.toml"
        path.write_text(text)
        path.chmod(0o600)
        return _hosts.load(path)


class Shell:
    """The OpenBao host: records each argv, answers with `code`, `out` and `err`."""

    def __init__(self, code: int = 0, out: str = TOKEN + "\n", err: str = "") -> None:
        self.calls: list[list[str]] = []
        self.timeouts: list[int] = []
        self.code, self.out, self.err = code, out, err

    def __call__(self, argv: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        self.timeouts.append(timeout)
        return subprocess.CompletedProcess(argv, self.code, self.out, self.err)


def a_run() -> _runner.Run:
    run = _runner.Run("release", [])
    run.current, run.declared = "identify", ("github", "openbao")
    return run


def minted(shell: Shell, repo: str = "crunchtools/demo") -> str:
    _openbao._MINTED.clear()
    try:
        hosts = load(VAULT + '[openbao]\nhost = "vault"\n')
        return _openbao.mint(a_run(), hosts, repo, shell, at_exit=on_exit)
    finally:
        _openbao._MINTED.clear()


# --- the hosts file -----------------------------------------------------------


def test_openbao_names_its_host_role() -> None:
    hosts = load(VAULT + '[openbao]\nhost = "vault"\n')
    assert hosts.openbao == "vault"
    assert load(VAULT).openbao is None


def test_openbao_refusals() -> None:
    cases = {
        "a role that is not one": VAULT + '[openbao]\nhost = "Vault!"\n',
        "a role with no table": '[openbao]\nhost = "vault"\n',
        "a role with no hostkey": '[host.vault]\nssh = "v"\nsrv = "/srv"\n'
        + '[openbao]\nhost = "vault"\n',
        "a github file beside it": VAULT
        + '[openbao]\nhost = "vault"\n[secrets]\ngithub = "/run/github"\n',
        "a key it does not know": VAULT + '[openbao]\nhost = "vault"\npath = "kv/x"\n',
    }
    for label, text in cases.items():
        try:
            raises(CannotRunError, lambda text=text: load(text))
        except AssertionError as exc:
            raise AssertionError(f"{label}: {exc}") from exc


def test_release_gets_the_mint_key_only_when_openbao_mints_and_never_the_deploy_key() -> None:
    files = {"desk": "/h/desk", "ssh": "/h/ssh", "openbao": "/h/mint"}
    minting = _hosts.Hosts(files=files, openbao="vault")
    assert life.mounts("release", minting) == [("desk", "/h/desk"), ("openbao", "/h/mint")]
    filed = _hosts.Hosts(files={**files, "github": "/h/github"})
    assert life.mounts("release", filed) == [("github", "/h/github"), ("desk", "/h/desk")]
    assert ("ssh", "/h/ssh") in life.mounts("deploy", filed)
    assert ("openbao", "/h/mint") not in life.mounts("deploy", minting)


def test_every_release_step_that_reads_github_declares_the_mint_key_not_ssh() -> None:
    for step in release.STEPS:
        assert "github" in step.needs and "openbao" in step.needs, step.name
        assert "ssh" not in step.needs, step.name


def test_the_mint_key_is_a_secret_the_hosts_file_names() -> None:
    hosts = load(VAULT + '[openbao]\nhost = "vault"\n[secrets]\nopenbao = "/h/mint"\n')
    assert hosts.files == {"openbao": "/h/mint"}


# --- minting ------------------------------------------------------------------


def test_mint_asks_the_forced_command_for_the_repo_alone_and_returns_the_token() -> None:
    shell = Shell()
    assert minted(shell) == TOKEN
    assert shell.calls == [["crunchtools/demo"]]
    assert shell.timeouts == [_openbao.MINT_TIMEOUT]


def test_mint_is_once_per_step() -> None:
    shell = Shell()
    hosts = load(VAULT + '[openbao]\nhost = "vault"\n')
    _openbao._MINTED.clear()
    try:
        run = a_run()
        for _ in range(2):
            _openbao.mint(
                run, hosts, "crunchtools/demo", shell, at_exit=lambda *a: NO_EXIT.append(a)
            )
    finally:
        _openbao._MINTED.clear()
    assert len(shell.calls) == 1
    assert NO_EXIT[-1] == (_openbao._revoke_held, (id(run), "crunchtools/demo"))


def test_a_renewal_replaces_the_held_token_and_the_step_end_revokes_only_it() -> None:
    later = "ghs_" + "G" * 36  # gatehouse: allow-secret
    hosts = load(VAULT + '[openbao]\nhost = "vault"\n')
    held: list[tuple[int, str]] = []
    revoked: list[str] = []

    def at_exit(hook: object, key: tuple[int, str]) -> None:
        assert hook is _openbao._revoke_held
        held.append(key)

    saved = _openbao.revoke
    _openbao._MINTED.clear()
    try:
        run = a_run()
        _openbao.mint(run, hosts, "crunchtools/demo", Shell(), at_exit)
        assert _openbao.renew(run, hosts, "crunchtools/demo", Shell(0, later + "\n"), at_exit)
        _openbao.revoke = lambda token, _api=None: revoked.append(token)
        assert held == [(id(run), "crunchtools/demo")] * 2
        for key in held:  # what atexit runs: each mint's hook, and only the first finds a token
            _openbao._revoke_held(key)
    finally:
        _openbao.revoke = saved
        _openbao._MINTED.clear()
    assert revoked == [later]


def test_each_step_mints_its_own() -> None:
    shell = Shell()
    hosts = load(VAULT + '[openbao]\nhost = "vault"\n')
    _openbao._MINTED.clear()
    try:
        for run in (a_run(), a_run()):
            _openbao.mint(run, hosts, "crunchtools/demo", shell, at_exit=on_exit)
    finally:
        _openbao._MINTED.clear()
    assert len(shell.calls) == 2


def test_mint_reaches_the_host_by_its_pinned_key_and_the_openbao_credential() -> None:
    made: list[tuple[tuple[object, ...], Shell]] = []

    class Ssh(Shell):
        def __init__(self, *args: object) -> None:
            super().__init__()
            made.append((args, self))

    vault = VAULT.replace('srv = "/srv"', 'srv = "/srv"\nport = 2222')
    hosts = load(vault + '[openbao]\nhost = "vault"\n')
    module = vars(_openbao._remote)
    saved = module["Ssh"]
    _openbao._MINTED.clear()
    try:
        module["Ssh"] = Ssh
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "ssh").write_text("deploy-key-FAKE\n")
            (Path(d) / "openbao").write_text("mint-key-FAKE\n")
            run = a_run()
            run.secrets_root = Path(d)
            assert _openbao.mint(run, hosts, "crunchtools/demo", at_exit=on_exit) == TOKEN
    finally:
        module["Ssh"] = saved
        _openbao._MINTED.clear()
    ((args, shell),) = made
    assert args == ("root@vault.example.org", 2222, "mint-key-FAKE", HOSTKEY, "vault")
    assert shell.calls == [["crunchtools/demo"]]
    assert shell.timeouts == [_openbao.MINT_TIMEOUT]


def test_the_longer_dotted_token_github_now_mints_is_a_token() -> None:
    # The shape only: 390 characters with '.', '-' and '_', as GitHub issued one.
    long = "ghs_" + ("A1b2.C3-d4_" * 36)[:386]  # gatehouse: allow-secret
    assert minted(Shell(0, long + "\n")) == long
    longest = "ghs_" + "A" * 2048  # gatehouse: allow-secret
    assert minted(Shell(0, longest + "\n")) == longest
    for bad in (long + " x", "ghs_" + "A" * 2049, "ghs_A.B\nC" * 5):
        raises(CannotRunError, lambda bad=bad: minted(Shell(0, bad + "\n")))


def test_a_host_that_mints_nothing_is_a_2_naming_its_last_line() -> None:
    err = "openbao-token: the Ashigaru App is not installed on crunchtools/demo\n"
    msg = raises(CannotRunError, lambda: minted(Shell(2, "", err)))
    assert "not installed on crunchtools/demo" in msg and "vault" in msg


def test_what_is_not_a_token_is_a_2_that_never_repeats_it() -> None:
    for out in ("", "ghp_personal-token-value\n", f"{TOKEN}\nextra\n", "secret-leak\n"):
        msg = raises(CannotRunError, lambda out=out: minted(Shell(0, out)))
        assert out.strip() == "" or out.strip().splitlines()[0] not in msg, msg


def test_mint_without_a_hostkey_or_role_cannot_run() -> None:
    run = a_run()
    raises(CannotRunError, lambda: _openbao.mint(run, _hosts.Hosts(), "crunchtools/demo"))


def test_revoke_deletes_the_installation_token_and_only_warns() -> None:
    calls: list[tuple[str, str]] = []

    class Fake(GitHub):
        def __init__(self, fail: bool) -> None:
            super().__init__(TOKEN)
            self.fail = fail

        def request(self, method: str, path: str, body: Any = None, *, accept: str = "") -> Any:
            calls.append((method, path))
            if self.fail:
                raise ApiError(method, path, 401, "Bad credentials")
            return body or accept or None

    _openbao.revoke(TOKEN, Fake(False))
    _openbao.revoke(TOKEN, Fake(True))
    assert calls == [("DELETE", "/installation/token")] * 2


# --- release.connect ----------------------------------------------------------


class Expiring:
    """GitHub as one token sees it: a 401 once its hour is up or it is revoked."""

    def __init__(self, token: str, clock: Callable[[], float], dead: set[str]) -> None:
        self.token, self.clock, self.dead, self.born = token, clock, dead, clock()

    def request(self, method: str, path: str, *_args: Any, **_kwargs: Any) -> Any:
        if self.token in self.dead or self.clock() - self.born >= 3600:
            raise ApiError(method, path, 401, "Bad credentials")
        return {"status": "in_progress", "token": self.token}

    def pages(self, path: str, _key: str | None = None) -> list[Any]:
        return [self.request("GET", path)]


def renewing(
    clock: Callable[[], float], dead: set[str]
) -> tuple[_openbao.Renewing, list[bool], list[str]]:
    asked: list[bool] = []
    dropped: list[str] = []

    def mint(fresh: bool) -> str:
        asked.append(fresh)
        return f"ghs_{len(asked):036d}"

    api = _openbao.Renewing(mint, lambda t: Expiring(t, clock, dead), clock, dropped.append)
    return api, asked, dropped


def test_a_landing_wait_past_the_tokens_hour_renews_it_and_never_sees_a_401() -> None:
    # The image step's 80-minute bootc build, polled every 30s by the real wait loop.
    now = [0.0]
    api, asked, dropped = renewing(lambda: now[0], set())
    seen: list[str] = []

    def probe() -> str | None:
        got = api.request("GET", "/repos/crunchtools/demo/actions/runs/1")
        seen.append(got["token"])
        return "done" if now[0] >= 80 * 60 else None

    def sleep(seconds: float) -> None:
        now[0] += seconds

    wait = _runner.Wait("the landing run", "https://example.org", 7200.0, 30.0)
    assert _runner.wait_for(probe, wait, (lambda: now[0], sleep)) == "done"
    assert asked == [False, True]
    assert dropped == [seen[0]]  # renewed on time, so the old one was still alive to revoke
    assert seen[-1] != seen[0] and set(seen) == {seen[0], seen[-1]}


def test_a_401_renews_once_and_tries_again_and_a_second_is_the_callers() -> None:
    dead: set[str] = set()
    api, asked, dropped = renewing(lambda: 0.0, dead)
    dead.add("ghs_" + "1".zfill(36))  # revoked under it, well inside the hour
    assert api.pages("/repos/crunchtools/demo/tags") == [
        {"status": "in_progress", "token": "ghs_" + "2".zfill(36)}
    ]
    assert asked == [False, True] and dropped == []  # a dead token is not revoked again
    dead.add("ghs_" + "2".zfill(36))
    dead.add("ghs_" + "3".zfill(36))
    msg = raises(ApiError, lambda: api.request("GET", "/repos/crunchtools/demo"))
    assert "401" in msg and asked == [False, True, True]


def test_an_error_that_is_not_a_401_is_never_a_renewal() -> None:
    class Missing(Expiring):
        def request(self, method: str, path: str, *_args: Any, **_kwargs: Any) -> Any:
            raise ApiError(method, path, 404, "Not Found")

    asked: list[bool] = []
    api = _openbao.Renewing(
        lambda fresh: asked.append(fresh) or TOKEN,
        lambda t: Missing(t, lambda: 0.0, set()),
        lambda: 0.0,
        lambda _t: None,
    )
    raises(ApiError, lambda: api.request("GET", "/repos/crunchtools/gone"))
    assert asked == [False]


def test_connect_mints_for_origins_repo_and_reads_no_github_file() -> None:
    asked: list[str] = []
    saved = (release._hosts.load, release.origin_repo, release._openbao.mint)
    try:
        release._hosts.load = lambda: _hosts.Hosts(openbao="vault")
        release.origin_repo = lambda: "crunchtools/demo"

        def mint(_run: _runner.Run, _hosts: _hosts.Hosts, repo: str) -> str:
            asked.append(repo)
            return TOKEN

        release._openbao.mint = mint
        run = _runner.Run("release", [])
        run.current, run.declared = "identify", ("openbao",)  # no github: a file read would 2
        api = release.connect(run)
    finally:
        release._hosts.load, release.origin_repo, release._openbao.mint = saved
    assert asked == ["crunchtools/demo"]
    assert vars(api)["_token"] == TOKEN


def launcher_names_ok(names: str) -> int:
    """bin/sdlc's own life_names_ok, lifted out of the launcher and run by sh."""
    text = (Path(__file__).resolve().parent.parent / "bin" / "sdlc").read_text()
    start = text.index("life_names_ok() {")
    body = text[start : text.index("\n}\n", start) + 3]
    return subprocess.run(
        ["sh", "-c", body + 'life_names_ok "$1"', "sh", names], check=False
    ).returncode


def test_the_launcher_knows_every_credential_the_image_names() -> None:
    # The image's life-mounts names openbao; a launcher that does not know it
    # refuses every release before a step runs.
    for name in _hosts.SECRET_NAMES:
        assert launcher_names_ok(name) == 0, name
    assert launcher_names_ok(",".join(_hosts.SECRET_NAMES)) == 0
    assert launcher_names_ok("github,vault") == 1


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
