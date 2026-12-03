"""`gate`'s scott-rules part: a change to one of Scott's rules waits for his yes.

A rule is fenced in the file that holds it:

  Markdown       <!-- scott-rule --> ... <!-- /scott-rule -->
  code, YAML     # scott-rule ... # /scott-rule
  a whole file   `scott-rule: whole-file` in its first five lines

Each marker is a line of its own. A fence left open runs to the end of the
file, so a dropped close marker widens what is protected, never narrows it.

A pull request is protected when it alters a line inside a fence on its merge
base or its head, adds or removes a marker, or touches a whole-file rule at all,
deletion and rename included. Moving a fenced file is protected too: the rule
went with it. Moving a fenced passage within its file, unchanged, is not: the
fences' text, in order, is what is compared. Both sides are read as data, a
hundred files to a GraphQL call; nothing the pull request wrote is executed.

Unprotected, the part passes without a call. Protected, it asks the Desk, with
the job's own Actions OIDC token (audience `ashigaru`) and no stored secret,
whether Scott approved this exact head. A Desk that has not been asked is asked,
with a short summary of what changed; one Scott said no to says so, and is not
asked again. Anything but an approval of the head is a failure, and a Desk
that cannot be reached, or answers in another shape, fails closed. GitHub's
code-owner review cannot do this job: seats open pull requests as Scott's own
account, and nobody can approve their own.
"""

from __future__ import annotations

import base64
import re
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from sdlc_jobs._github import OPENER, Api, ApiError, CannotRunError, GitHub, mask

DESK = "ashigaru.crunchtools.com"
AUDIENCE = "ashigaru"
OIDC = ("ACTIONS_ID_TOKEN_REQUEST_URL", "ACTIONS_ID_TOKEN_REQUEST_TOKEN")
WAITING = "Waiting on Scott's approval of a rule change"
DECLINED = "Scott declined this rule change"
WHOLE_FILE = "scott-rule: whole-file"
WHOLE_FILE_LINES = 5
SUMMARY_CHARS = 400
BATCH = 100  # files per GraphQL read
NOT_FOUND = 404

_OPEN = re.compile(r"\s*(?:<!--\s*scott-rule\s*-->|#\s*scott-rule)\s*")
_CLOSE = re.compile(r"\s*(?:<!--\s*/scott-rule\s*-->|#\s*/scott-rule)\s*")


# --- what a change touches ---------------------------------------------------


def is_marker(line: str) -> bool:
    return bool(_OPEN.fullmatch(line) or _CLOSE.fullmatch(line))


def whole_file(lines: list[str]) -> bool:
    return any(WHOLE_FILE in line for line in lines[:WHOLE_FILE_LINES])


def fenced(lines: list[str]) -> set[int]:
    """0-based indexes of every line inside a fence, its markers included.

    A close marker with no open one is still a marker, and still counted.
    """
    inside, out = False, set()
    for i, line in enumerate(lines):
        if _OPEN.fullmatch(line):
            inside = True
        if inside or _CLOSE.fullmatch(line):
            out.add(i)
        if _CLOSE.fullmatch(line):
            inside = False
    return out


def blocks(lines: list[str]) -> list[tuple[int, int]]:
    """Each fence as [start, end) over `lines`, its markers included."""
    out: list[tuple[int, int]] = []
    for i in sorted(fenced(lines)):
        if out and out[-1][1] == i:
            out[-1] = (out[-1][0], i + 1)
        else:
            out.append((i, i + 1))
    return out


def _whole(path: str, old: str | None, new: str | None, old_path: str | None) -> str | None:
    """judge() for a whole-file rule: any change to it at all."""
    if old is None:
        return "new whole-file rule"
    if new is None:
        return "whole-file rule deleted"
    if old_path and old_path != path:
        return f"whole-file rule renamed from {old_path}"
    return "whole-file rule edited" if old != new else None


def judge(path: str, old: str | None, new: str | None, old_path: str | None = None) -> str | None:
    """What a change to one file does to a rule, or None when it touches none.

    `old` is the merge base's text (None: the file is new), `new` the head's
    (None: deleted), `old_path` the name it had before a rename.
    """
    before = old.splitlines() if old is not None else []
    after = new.splitlines() if new is not None else []
    if whole_file(before) or whole_file(after):
        return _whole(path, old, new, old_path)
    was, now = blocks(before), blocks(after)
    if old_path and old_path != path and was:
        return f"fenced rule moved from {old_path}"
    if new is None and was:
        return "file holding a fenced rule deleted"
    # The fences' own text, in order, is the rule: an edit anywhere else only
    # shifts it. Comparing that is linear, where a minimal diff need not be.
    old_rules = [before[i:j] for i, j in was]
    new_rules = [after[i:j] for i, j in now]
    if old_rules == new_rules:
        return None
    k = next(
        (n for n, (x, y) in enumerate(zip(old_rules, new_rules, strict=False)) if x != y),
        min(len(old_rules), len(new_rules)),
    )
    marker = sum(map(is_marker, before)) != sum(map(is_marker, after))
    what = "fence marker added or removed" if marker else "fenced passage edited"
    i, j = now[k] if k < len(now) else was[k]
    return f"{what}, {'' if k < len(now) else 'was '}lines {i + 1}-{j}"


# --- reading both sides ------------------------------------------------------


def _text(api: Api, repo: str, path: str, ref: str) -> str:
    """The file at `ref` as text, through the blob API when the contents API will not carry it."""
    try:
        got = api.request("GET", f"/repos/{repo}/contents/{urllib.parse.quote(path)}?ref={ref}")
    except ApiError as err:
        if err.status == NOT_FOUND:
            raise CannotRunError(f"{path} is listed as changed but is not at {ref[:7]}") from err
        raise
    if not isinstance(got, dict):
        raise CannotRunError(f"{path} at {ref[:7]} is a directory, not a file")
    kind = got.get("type")
    if kind == "symlink":
        return str(got.get("target") or "")
    if kind == "submodule":
        return str(got.get("sha") or "")
    content, encoding = got.get("content"), got.get("encoding")
    if encoding != "base64" or not content:
        if got.get("size") and got.get("sha"):  # over 1 MB: the contents API leaves it out
            blob = api.request("GET", f"/repos/{repo}/git/blobs/{got['sha']}")
            content, encoding = blob.get("content"), blob.get("encoding")
        else:
            content, encoding = "", "base64"
    if encoding != "base64":
        raise CannotRunError(f"{path} at {ref[:7]} came back as {encoding!r}, not base64")
    return base64.b64decode(content or "").decode("utf-8", errors="replace")


def _texts(api: Api, repo: str, wanted: list[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """{(ref, path): text}, BATCH files to a GraphQL call rather than one REST call each.

    Paths travel as variables, never spliced into the query. A blob GraphQL
    truncates is read again by REST; a binary one reads as empty, as nothing
    in it can be a fence.
    """
    owner, name = repo.split("/", 1)
    out: dict[tuple[str, str], str] = {}
    for start in range(0, len(wanted), BATCH):
        chunk = wanted[start : start + BATCH]
        params = "".join(f", $e{i}: String!" for i in range(len(chunk)))
        fields = " ".join(
            f"f{i}: object(expression: $e{i}) {{ ... on Blob {{ text isTruncated }} }}"
            for i in range(len(chunk))
        )
        query = (
            f"query($o: String!, $n: String!{params}) "
            f"{{ repository(owner: $o, name: $n) {{ {fields} }} }}"
        )
        variables = {"o": owner, "n": name}
        variables.update({f"e{i}": f"{ref}:{path}" for i, (ref, path) in enumerate(chunk)})
        got = api.request("POST", "/graphql", {"query": query, "variables": variables}) or {}
        found = (got.get("data") or {}).get("repository")
        if got.get("errors") or not isinstance(found, dict):
            raise CannotRunError(f"GraphQL could not read the changed files: {got.get('errors')}")
        for i, (ref, path) in enumerate(chunk):
            blob = found.get(f"f{i}")
            if blob is None:
                raise CannotRunError(f"{path} is listed as changed but is not at {ref[:7]}")
            truncated = blob.get("isTruncated")
            out[ref, path] = _text(api, repo, path, ref) if truncated else blob.get("text") or ""
    return out


def protected(api: Api, repo: str, pr: Mapping[str, Any]) -> list[str]:
    """`path: what changed` for every rule the pull request touches."""
    number = pr["number"]
    head = (pr.get("head") or {}).get("sha") or ""
    base = (pr.get("base") or {}).get("sha") or ""
    if not head or not base:
        raise CannotRunError("the pull request names no base or head sha")
    files = api.pages(f"/repos/{repo}/pulls/{number}/files")
    changed_files = int(api.request("GET", f"/repos/{repo}/pulls/{number}")["changed_files"])
    if len(files) < changed_files:
        # As _guard: past GitHub's 3,000-entry list a rule change could hide
        # in what was not listed, so the whole pull request is Scott's call.
        return [
            f"the PR changes {changed_files} files and GitHub lists only {len(files)}, "
            "so a rule change cannot be ruled out"
        ]
    if not files:
        return []
    compare = api.request("GET", f"/repos/{repo}/compare/{base}...{head}")
    merge_base = ((compare or {}).get("merge_base_commit") or {}).get("sha") or ""
    if not merge_base:
        raise CannotRunError(f"no merge base for {base[:7]}...{head[:7]}")
    sides = []  # (path, status, old_path, old ref or None, new ref or None)
    for changed in files:
        path, status = changed["filename"], changed.get("status")
        if status == "unchanged":
            continue
        old_ref = None if status in ("added", "copied") else merge_base
        new_ref = None if status == "removed" else head
        sides.append((path, status, changed.get("previous_filename") or path, old_ref, new_ref))
    wanted = [(r, old_path) for _, _, old_path, r, _ in sides if r]
    wanted += [(r, path) for path, _, _, _, r in sides if r]
    text = _texts(api, repo, wanted)
    out = []
    for path, status, old_path, old_ref, new_ref in sides:
        old = text[old_ref, old_path] if old_ref else None
        new = text[new_ref, path] if new_ref else None
        why = judge(path, old, new, old_path if status == "renamed" else None)
        if why:
            out.append(f"{path}: {why}")
    return out


def summary(passages: list[str]) -> str:
    text = "; ".join(passages)
    return text if len(text) <= SUMMARY_CHARS else text[: SUMMARY_CHARS - 1] + "…"


# --- asking the Desk ---------------------------------------------------------


@dataclass
class Desk:
    """The Desk's rule-approval endpoint, reached as the job's own OIDC identity.

    Both hops go through GitHub's client, so a redirect never carries a token
    to another host and an error status is a CannotRunError.
    """

    env: Mapping[str, str]
    opener: Callable[..., Any] = OPENER.open
    host: str = DESK

    def token(self) -> str:
        url, bearer = (self.env.get(k, "") for k in OIDC)
        if not url or not bearer:
            raise CannotRunError(
                "no OIDC request variables: this repo's ci.yml gate job needs `id-token: write`"
            )
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "https" or not parts.netloc:
            raise CannotRunError("the OIDC token request URL is not https")
        query = f"{parts.query}&audience={AUDIENCE}" if parts.query else f"audience={AUDIENCE}"
        mint = GitHub(bearer, host=parts.netloc, opener=self.opener)
        value = (mint.request("GET", f"{parts.path or '/'}?{query}") or {}).get("value")
        if not isinstance(value, str) or not value:
            raise CannotRunError("the OIDC token request answered no token")
        mask(value)
        return value

    def ask(self, repo: str, number: int, sha: str, passages: list[str]) -> str:
        """`approved`, `declined` or `waiting` for this head; asks the Desk when nobody has."""
        desk = GitHub(self.token(), host=self.host, opener=self.opener)
        path = f"/api/rule-approvals/{repo}/{number}"
        got = desk.request("GET", f"{path}?sha={sha}")
        if not (
            isinstance(got, dict)
            and isinstance(got.get("approved"), bool)
            and isinstance(got.get("asked"), bool)
            and isinstance(got.get("declined", False), bool)
        ):
            raise CannotRunError("the Desk did not answer {approved, asked, declined}")
        if got["approved"]:
            return "approved"
        if got.get("declined"):
            return "declined"  # asked already: a no is not asked again
        if not got["asked"]:
            desk.request("POST", path, {"sha": sha, "summary": summary(passages)})
        return "waiting"


def verdict(api: Api, repo: str, pr: Mapping[str, Any], desk: Desk) -> tuple[str | None, bool]:
    """(why the head may not merge yet, or None; whether the Desk could not answer)."""
    passages = protected(api, repo, pr)
    if not passages:
        print("scott-rules: no fenced rule changed.")
        return None, False
    for line in passages:
        print(f"scott-rules: {line}")
    head = pr["head"]["sha"]
    try:
        state = desk.ask(repo, int(pr["number"]), head, passages)
    except (CannotRunError, ValueError) as err:  # ValueError: an answer that is not JSON
        return f"{WAITING}: the Desk could not be asked ({err}), so this fails closed", True
    if state == "approved":
        print(f"scott-rules: Scott approved {head[:7]}.")
        return None, False
    if state == "declined":
        return f"{DECLINED} at {head[:7]}", False
    return f"{WAITING} at {head[:7]}", False
