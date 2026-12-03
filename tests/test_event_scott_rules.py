#!/usr/bin/env python3
"""sdlc_jobs/_scott_rules.py, against fixture trees and a fake Desk.

A change to one of Scott's fenced rules waits for his yes, and everything else
passes without a call. Pinned here:

  - judge() per case under tests/fixtures/scott-rules/<case>/{base,head}: an edit
    or insert inside a fence, a marker added or removed, an unclosed fence
    running to the end of the file, and a whole-file rule edited, deleted,
    renamed or added are protected; so is a fenced file that only moved; edits
    outside every fence, and unrelated new files, are not
  - protected() end to end over a fake GraphQL that answers from the trees by
    `ref:path` (merge base -> base tree, head -> head tree): every side in one
    call per 100 files, paths only as variables, a truncated blob re-read by
    REST, a missing blob or a GraphQL error exit 2; and the 3,000-file cap: a
    list shorter than changed_files is protected with nothing read
  - the Desk: approved passes with no POST; asked, declined and stale approvals
    fail and never POST; an unasked head is POSTed once; a Desk that is down, an
    answer of another shape, or no OIDC variables exit 2 and say "fails closed";
    an unprotected change never reaches the Desk
  - the credential: the OIDC request token goes to the token URL only, the
    minted JWT to the Desk only, and the POST body is {sha, summary}
  - through gate.main: exit 0 for approved or unprotected, 1 for waiting or
    declined, and `gate scott-rules:` printed
  - summary() cuts at 400 characters

Run: python3 tests/test_event_scott_rules.py
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import sys
import urllib.error
import urllib.request
from typing import Any

import sdlc_root
from fake_github import FakeGitHub, check, finish
from fake_https import Site

from sdlc_jobs import _scott_rules as rules
from sdlc_jobs import gate
from sdlc_jobs._github import APP_LOGIN, CANNOT_RUN, CannotRunError, SafeRedirect
from sdlc_jobs._scott_rules import Desk

FIXTURES = sdlc_root.ROOT / "tests" / "fixtures" / "scott-rules"
REPO = "o/r"
HEAD = "f" * 40
OLD_HEAD = "e" * 40
BASE = "b" * 40
MB = "a" * 40
TOKEN_URL = "https://token.actions.example/x?api-version=2.0"
DESK_GET = f"https://ashigaru.crunchtools.com/api/rule-approvals/o/r/7?sha={HEAD}"
DESK_OLD = f"https://ashigaru.crunchtools.com/api/rule-approvals/o/r/7?sha={OLD_HEAD}"
DESK_POST = "https://ashigaru.crunchtools.com/api/rule-approvals/o/r/7"
OIDC_ENV = {
    "ACTIONS_ID_TOKEN_REQUEST_URL": TOKEN_URL,
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "req-tok",
}
CLEAN = "Gatehouse found no issues.\n\n<!-- gatehouse review complete -->"
GATE_ENV = {"GITHUB_REPOSITORY": REPO, "SDLC_AI": "success", "SDLC_WRITE": "success"}

# case -> (protected, words every reason must contain)
CASES: dict[str, tuple[bool, tuple[str, ...]]] = {
    "fenced-edit-md": (True, ("fenced passage edited", "lines")),
    "fenced-edit-code": (True, ("fenced passage edited",)),
    "insert-inside-fence": (True, ("fenced passage edited",)),
    "marker-removed": (True, ("marker",)),
    "marker-added": (True, ("marker",)),
    "whole-file-edit": (True, ("whole-file rule edited",)),
    "whole-file-deleted": (True, ("whole-file rule deleted",)),
    "whole-file-renamed": (True, ("whole-file rule renamed from policy.py",)),
    "whole-file-added": (True, ("new whole-file rule",)),
    "unprotected": (False, ()),
    "fenced-file-renamed": (True, ("fenced rule moved from RULES.md",)),
    "unclosed-fence": (True, ("fenced passage edited",)),
}


# --- fixture trees ------------------------------------------------------------


def tree(case: str, side: str) -> dict[str, str]:
    root = FIXTURES / case / side
    if not root.is_dir():
        return {}
    return {str(p.relative_to(root)): p.read_text() for p in sorted(root.rglob("*")) if p.is_file()}


def renames(case: str) -> dict[str, str]:
    path = FIXTURES / case / "renames.json"
    return json.loads(path.read_text()) if path.is_file() else {}


def changed_files(case: str) -> list[dict[str, Any]]:
    """What GET pulls/N/files would say, derived from the two trees."""
    base, head, moved = tree(case, "base"), tree(case, "head"), renames(case)
    out: list[dict[str, Any]] = []
    for path in sorted(head):
        if path in moved:
            out.append({"filename": path, "status": "renamed", "previous_filename": moved[path]})
        elif path not in base:
            out.append({"filename": path, "status": "added"})
        elif base[path] != head[path]:
            out.append({"filename": path, "status": "modified"})
    out += [
        {"filename": p, "status": "removed"}
        for p in sorted(base)
        if p not in head and p not in moved.values()
    ]
    return out


def rest(case: str, side: str, name: str) -> dict[str, Any]:
    """GET contents/<name> as GitHub answers it, from one side's tree."""
    raw = tree(case, side)[name].encode()
    return {
        "type": "file",
        "encoding": "base64",
        "content": base64.encodebytes(raw).decode(),
        "sha": "0" * 40,
        "size": len(raw),
    }


class Contents(FakeGitHub):
    """FakeGitHub whose POST /graphql answers each `ref:path` variable from the
    case's trees (the merge base's or the head's). Every blob asked for is kept
    in `reads`, as `ref:path`; one named in `truncate` comes back truncated."""

    def __init__(self, routes: Any, case: str, truncate: tuple[str, ...] = ()) -> None:
        super().__init__({**routes, ("POST", "/graphql"): self.graphql})
        self.case, self.truncate = case, truncate
        self.reads: list[str] = []

    def graphql(self, body: Any) -> Any:
        found: dict[str, Any] = {}
        for key, expr in body["variables"].items():
            if not key.startswith("e"):
                continue
            ref, _, name = expr.partition(":")
            self.reads.append(expr)
            files = tree(self.case, "base" if ref == MB else "head")
            if name not in files:
                found[f"f{key[1:]}"] = None
            elif name in self.truncate:
                found[f"f{key[1:]}"] = {"text": files[name][:10], "isTruncated": True}
            else:
                found[f"f{key[1:]}"] = {"text": files[name], "isTruncated": False}
        return {"data": {"repository": found}}


def pr_api(
    case: str,
    *,
    files: list[dict[str, Any]] | None = None,
    total: int | None = None,
    truncate: tuple[str, ...] = (),
) -> Contents:
    listed = changed_files(case) if files is None else files
    return Contents(
        {
            ("GET", f"/repos/{REPO}/pulls/7/files"): listed,
            ("GET", f"/repos/{REPO}/pulls/7"): {
                "changed_files": len(listed) if total is None else total
            },
            ("GET", f"/repos/{REPO}/compare/*"): {"merge_base_commit": {"sha": MB}},
            ("GET", f"/repos/{REPO}/pulls/7/reviews"): [
                {
                    "id": 1,
                    "user": {"login": APP_LOGIN},
                    "body": CLEAN,
                    "commit_id": HEAD,
                    "html_url": "https://x/r/1",
                }
            ],
            ("GET", f"/repos/{REPO}/pulls/7/comments"): [],
            ("GET", f"/repos/{REPO}/pulls/7/commits"): [{"sha": HEAD}],
            ("GET", f"/repos/{REPO}/issues/7/comments"): [],
            # REST is only for a blob GraphQL truncated: `?` in a pattern keeps the query.
            **{
                ("GET", f"/repos/{REPO}/contents/{name}?ref={ref}"): rest(case, side, name)
                for side, ref in (("base", MB), ("head", HEAD))
                for name in truncate
                if name in tree(case, side)
            },
        },
        case,
        truncate,
    )


def pull(head: str = HEAD) -> dict[str, Any]:
    return {
        "number": 7,
        "user": {"login": "dev"},
        "head": {"sha": head, "ref": "feat/x", "repo": {"full_name": REPO}},
        "base": {"sha": BASE},
    }


# --- the Desk -------------------------------------------------------------------


def js(obj: Any, status: int = 200) -> tuple[int, bytes, str]:
    return status, json.dumps(obj).encode(), ""


def desk_site(pages: dict[str, tuple[int, bytes, str]] | None = None) -> tuple[Desk, Site]:
    table = {
        f"{TOKEN_URL}&audience=ashigaru": js({"value": "oidc-jwt"}),
        DESK_POST: js({}),
        **(pages or {}),
    }
    site = Site(table)
    opener = urllib.request.build_opener(SafeRedirect, site).open
    return Desk(OIDC_ENV, opener=opener), site


def desk_says(**answer: Any) -> tuple[Desk, Site]:
    return desk_site({DESK_GET: js(answer)})


def posts(site: Site) -> list[urllib.request.Request]:
    return [r for r in site.seen if r.get_method() == "POST"]


def header(req: urllib.request.Request, name: str) -> str:
    return req.get_header(name.capitalize()) or ""


def run_gate(api: FakeGitHub, desk: Desk, env: dict[str, str] | None = None) -> tuple[int, str]:
    event = {"pull_request": pull()}
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        code = gate.main(
            "pull_request_target",
            event,
            GATE_ENV if env is None else env,
            reach=gate.Reach(api=api, sleep=lambda _s: None, desk=desk),
        )
    return code, out.getvalue()


def verdict(case: str, desk: Desk) -> tuple[str | None, bool, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        why, unreachable = rules.verdict(pr_api(case), REPO, pull(), desk)
    return why, unreachable, out.getvalue()


# --- a. judge() per case ----------------------------------------------------------

for case, (is_protected, words) in CASES.items():
    base, head, moved = tree(case, "base"), tree(case, "head"), renames(case)
    got: list[str] = []
    for entry in changed_files(case):
        path, prev = entry["filename"], entry.get("previous_filename")
        old = base.get(prev or path)
        new = head.get(path) if entry["status"] != "removed" else None
        why = rules.judge(path, old, new, prev if entry["status"] == "renamed" else None)
        if why:
            got.append(why)
    check(f"judge {case}: protected={is_protected}", bool(got) == is_protected, str(got))
    for word in words:
        check(f"judge {case}: reason says {word!r}", any(word in g for g in got), str(got))

check(
    "judge: a whole-file rule left alone is not a change",
    rules.judge("p.py", "# scott-rule: whole-file\nx\n", "# scott-rule: whole-file\nx\n") is None,
)
check(
    "judge: whole-file marker after line 5 does not count",
    rules.judge(
        "p.py",
        "1\n2\n3\n4\n5\n# scott-rule: whole-file\n",
        "1\n2\n3\n4\n5\n# scott-rule: whole-file\nx\n",
    )
    is None,
)
check(
    "judge: deleting a file that held a fence is protected",
    "deleted" in (rules.judge("a.yml", "# scott-rule\nx\n# /scott-rule\n", None) or ""),
)

# --- b. protected() end to end ----------------------------------------------------

for case, (is_protected, words) in CASES.items():
    api = pr_api(case)
    found = rules.protected(api, REPO, pull())
    check(f"protected {case}: {is_protected}", bool(found) == is_protected, str(found))
    check(
        f"protected {case}: names the path",
        all(any(f["filename"] in p for f in changed_files(case)) for p in found),
        str(found),
    )
    for word in words:
        check(f"protected {case}: says {word!r}", any(word in p for p in found), str(found))
    check(
        f"protected {case}: reads both sides by ref, in one GraphQL call and no REST",
        all(r.startswith((f"{MB}:", f"{HEAD}:")) for r in api.reads)
        and len(api.made("POST", "/graphql")) == 1
        and not [c for c in api.calls if "/contents/" in c[1]],
        str(api.reads),
    )

# the old name is read at the merge base, the new at the head
api = pr_api("whole-file-renamed")
rules.protected(api, REPO, pull())
check(
    "rename reads the old path at the merge base and the new at the head",
    api.reads == [f"{MB}:policy.py", f"{HEAD}:rules/policy.py"],
    str(api.reads),
)
query = api.made("POST", "/graphql")[0][2]
check(
    "a path is a GraphQL variable, never spliced into the query",
    "policy.py" not in query["query"] and query["variables"]["o"] == "o",
)
# a blob GraphQL truncates is read again by REST, at the same ref
api = pr_api("whole-file-edit", truncate=("policy.py",))
found = rules.protected(api, REPO, pull())
check(
    "truncated blob: re-read by REST, still judged",
    bool(found)
    and [c[1] for c in api.calls if "/contents/" in c[1]]
    == [f"/repos/o/r/contents/policy.py?ref={MB}", f"/repos/o/r/contents/policy.py?ref={HEAD}"],
    str(found),
)
# more files than one batch: one GraphQL call per BATCH, every side read
many = [{"filename": "RULES.md", "status": "modified"}] * (rules.BATCH + 1)
api = pr_api("unprotected", files=many)
rules.protected(api, REPO, pull())
check(
    "past one batch: three calls for 202 reads",
    len(api.made("POST", "/graphql")) == 3 and len(api.reads) == 2 * (rules.BATCH + 1),
    str(len(api.made("POST", "/graphql"))),
)
# a listed file GraphQL cannot find, or a GraphQL error, cannot be judged: exit 2
api = pr_api("unprotected", files=[{"filename": "gone.md", "status": "modified"}])
try:
    rules.protected(api, REPO, pull())
    raised = ""
except CannotRunError as err:
    raised = str(err)
check("a listed file missing from its ref cannot run", "gone.md" in raised, raised)
api = pr_api("unprotected", files=[{"filename": "RULES.md", "status": "modified"}])
refused = {"errors": [{"message": "rate limited"}], "data": None}
api.routes["POST", "/graphql"] = lambda _body: refused
try:
    rules.protected(api, REPO, pull())
    raised = ""
except CannotRunError as err:
    raised = str(err)
check("a GraphQL error cannot run", "rate limited" in raised, raised)
api = pr_api("unprotected", files=[])
check(
    "no files: nothing protected, no compare",
    rules.protected(api, REPO, pull()) == [] and not api.made("GET", "*compare*"),
)
api = pr_api("unprotected", files=[{"filename": "RULES.md", "status": "unchanged"}])
check("unchanged status is skipped", rules.protected(api, REPO, pull()) == [])

# The fences' text, in order, is the rule: lines around it may move it.
fence = "<!-- scott-rule -->\nAlways ask.\n<!-- /scott-rule -->\n"
check(
    "a fenced passage moved down by an edit above it is not protected",
    rules.judge("R.md", f"intro\n{fence}", f"intro\nmore\nand more\n{fence}") is None,
)
check(
    "a duplicated fenced passage is protected",
    rules.judge("R.md", fence, fence + fence) is not None,
)
check(
    "a stray close marker outside any fence is protected, as a marker",
    "marker" in (rules.judge("R.md", "a\n", "a\n<!-- /scott-rule -->\n") or ""),
)

# --- e. the 3,000-file cap ----------------------------------------------------------

api = pr_api("unprotected", files=[{"filename": "a.md", "status": "added"}], total=3001)
found = rules.protected(api, REPO, pull())
check(
    "capped list: one passage, rule change cannot be ruled out",
    len(found) == 1 and "cannot be ruled out" in found[0],
    str(found),
)
check(
    "capped list: no read or compare call",
    not api.reads and not [c for c in api.calls if "/contents/" in c[1] or "/compare/" in c[1]],
)

# --- f. summary ------------------------------------------------------------------------

check("summary keeps a short text", rules.summary(["a: x", "b: y"]) == "a: x; b: y")
long = rules.summary(["x" * 300, "y" * 300])
check("summary cuts at 400 chars", len(long) == 400 and long.endswith("…"), str(len(long)))
check("summary of exactly 400 is whole", len(rules.summary(["z" * 400])) == 400)

# --- c. the Desk -------------------------------------------------------------------------

PROT = "fenced-edit-md"

desk, site = desk_says(approved=True, asked=True)
why, unreachable, said = verdict(PROT, desk)
check("approved: passes", why is None and not unreachable and "approved" in said, str(why))
check("approved: no POST", not posts(site))
token_req, get_req = site.seen[0], site.seen[1]
check("token URL gets the audience", token_req.full_url == f"{TOKEN_URL}&audience=ashigaru")
check(
    "token request carries the request token",
    header(token_req, "authorization") == "Bearer req-tok",
)
check("token request is a GET", token_req.get_method() == "GET")
check("desk GET asks for this sha", get_req.full_url == DESK_GET and get_req.get_method() == "GET")
check("desk GET carries the minted JWT", header(get_req, "authorization") == "Bearer oidc-jwt")
check(
    "request token never reaches the Desk",
    all("req-tok" not in header(r, "authorization") for r in site.seen[1:]),
)

desk, site = desk_says(approved=False, asked=True)
why, unreachable, _ = verdict(PROT, desk)
check(
    "asked, not approved: waiting",
    why is not None and why.startswith(rules.WAITING) and not unreachable,
    str(why),
)
check("asked, not approved: no POST", not posts(site))

desk, site = desk_says(approved=False, asked=False)
why, unreachable, said = verdict(PROT, desk)
check("neither: waiting", why is not None and why.startswith(rules.WAITING), str(why))
sent = posts(site)
check("neither: POST once", len(sent) == 1, str(len(sent)))
if sent:
    body = json.loads(sent[0].data)
    check("POST goes to the approval URL", sent[0].full_url == DESK_POST)
    check("POST carries the JWT", header(sent[0], "authorization") == "Bearer oidc-jwt")
    check("POST is JSON", header(sent[0], "content-type") == "application/json")
    check("POST body is exactly {sha, summary}", set(body) == {"sha", "summary"}, str(body))
    check("POST body names the head", body.get("sha") == HEAD)
    check(
        "POST summary names the file, within 400",
        "RULES.md" in body["summary"] and len(body["summary"]) <= 400,
    )

desk, site = desk_says(approved=False, asked=True, declined=True)
why, unreachable, _ = verdict(PROT, desk)
check(
    "declined: fails with Scott declined",
    why is not None and why.startswith(rules.DECLINED) and not unreachable,
    str(why),
)
check("declined: no POST", not posts(site))
desk, site = desk_says(approved=False, asked=False, declined=True)
verdict(PROT, desk)
check("declined and not asked: still no POST", not posts(site))

# stale: the Desk approved an older head only
desk, site = desk_site(
    {
        DESK_GET: js({"approved": False, "asked": True}),
        DESK_OLD: js({"approved": True, "asked": True}),
    }
)
why, _, _ = verdict(PROT, desk)
check("stale approval: waiting", why is not None and why.startswith(rules.WAITING), str(why))
check("stale approval: only the new head is asked", all(r.full_url != DESK_OLD for r in site.seen))

# Desk down
desk, site = desk_site({DESK_GET: (503, b"down", "")})
why, unreachable, _ = verdict(PROT, desk)
check("503: unreachable and fails closed", unreachable and "fails closed" in (why or ""), str(why))


def refuse(*_a: Any, **_k: Any) -> Any:
    raise urllib.error.URLError("no route to host")


why, unreachable, _ = verdict(PROT, Desk(OIDC_ENV, opener=refuse))
check("URLError: unreachable and fails closed", unreachable and "fails closed" in (why or ""))
desk, site = desk_site({DESK_GET: (200, b"<html>", "")})
why, unreachable, _ = verdict(PROT, desk)
check("non-JSON answer: unreachable", unreachable and "fails closed" in (why or ""), str(why))
for bad in (
    {"approved": "yes", "asked": True},
    {"approved": True},
    [1],
    {"approved": False, "asked": True, "declined": "no"},
):
    desk, site = desk_site({DESK_GET: js(bad)})
    why, unreachable, _ = verdict(PROT, desk)
    check(f"malformed answer {bad!r}: unreachable", unreachable, str(why))
    check(f"malformed answer {bad!r}: no POST", not posts(site))
desk, site = desk_site({f"{TOKEN_URL}&audience=ashigaru": js({"nope": 1})})
check("token answer without a value: unreachable", verdict(PROT, desk)[1])

no_oidc = Desk({}, opener=urllib.request.build_opener(Site({})).open)
why, unreachable, _ = verdict(PROT, no_oidc)
check(
    "no OIDC env: unreachable, names id-token", unreachable and "id-token" in (why or ""), str(why)
)

# unprotected: the Site is never touched
desk, site = desk_says(approved=True, asked=True)
why, unreachable, said = verdict("unprotected", desk)
check("unprotected: passes", why is None and not unreachable and "no fenced rule" in said)
check("unprotected: no request to the Desk at all", not site.seen)

# --- d. through gate.main -----------------------------------------------------------------

desk, site = desk_says(approved=True, asked=True)
code, text = run_gate(pr_api(PROT), desk)
check("gate: approved exits 0", code == 0, text)
check("gate: prints gate scott-rules: ok", "gate scott-rules: ok" in text, text)

desk, site = desk_says(approved=False, asked=True)
code, text = run_gate(pr_api(PROT), desk)
check("gate: waiting exits 1", code == 1, text)
check(
    "gate: prints gate scott-rules: FAIL", "gate scott-rules: FAIL: " + rules.WAITING in text, text
)
check("gate: other parts still ok", "gate triage: ok" in text and "gate needs: ok" in text, text)

desk, site = desk_says(approved=False, asked=False)
code, text = run_gate(pr_api(PROT), desk)
check("gate: unasked exits 1 after one POST", code == 1 and len(posts(site)) == 1, text)

desk, site = desk_says(approved=False, asked=True, declined=True)
code, text = run_gate(pr_api(PROT), desk)
check("gate: declined exits 1", code == 1 and "Scott declined" in text and not posts(site), text)

desk, site = desk_site({DESK_GET: (503, b"", "")})
code, text = run_gate(pr_api(PROT), desk)
check("gate: Desk down exits 2", code == CANNOT_RUN and "fails closed" in text, text)

code, text = run_gate(pr_api(PROT), Desk({}, opener=urllib.request.build_opener(Site({})).open))
check("gate: no OIDC exits 2", code == CANNOT_RUN and "id-token" in text, text)

desk, site = desk_site({DESK_GET: js({"approved": 1})})
code, text = run_gate(pr_api(PROT), desk)
check("gate: malformed Desk answer exits 2", code == CANNOT_RUN, text)

desk, site = desk_says(approved=False, asked=False)
code, text = run_gate(pr_api("unprotected"), desk)
check("gate: unprotected exits 0 with no Desk request", code == 0 and not site.seen, text)
check("gate: unprotected prints gate scott-rules: ok", "gate scott-rules: ok" in text, text)

if __name__ == "__main__":
    sys.exit(finish())
