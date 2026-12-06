"""The release commit `write` makes without a chore/release-X.Y.Z branch (crunchtools/sdlc#299).

`release_edits` works out the new text of every file a release moves: the
version in pyproject.toml, package.json or a hatch version file, the files a
repo lists under `[tool.sdlc] version-files`, uv.lock's root package, and the
CHANGELOG's Unreleased section rolled into the new version, with every
changelog.d fragment compiled into it and deleted (a2408). `check` runs the
same function on its checkout to refuse a dispatch in seconds. It only
computes text: the caller reads the files, through `read`, lists the tree's
paths for the fragments, and commits what it returns, a None being a deletion.

A fragment is changelog.d/<item-or-slug>.md: its first line names a Keep a
Changelog section (Added, Changed, Deprecated, Removed, Fixed, Security), and
the rest is the entry, bullets or plain prose. A pull request adds its own file
and never touches CHANGELOG.md, so two of them never edit the same lines, and a
squash merge of one cut before a release cannot drop its entry under the
released heading (acquacotta#309, ashigaru#394). A repo with no fragments
releases exactly as it did.

`frozen_additions` is the other rule a CHANGELOG keeps: a released section is
frozen, so an entry a change adds under one belongs in Unreleased. A rebase or
merge that moves it there says nothing (trentina's #979 under 6.33.0).

`disagreements` is the third: the version the tree states, the CHANGELOG's
newest release, a package's `__version__` and each listed version file say the
same version, and so does each Containerfile's version LABEL. `check` asks it of
every pull request, so a pyproject.toml left at "0", a stale `__version__` or a
stale LABEL fails there and not at release time, where `write` or the
constitution's R2 refused it with an `::error::` nobody was watching.
"""

from __future__ import annotations

import json
import re
import tomllib
from collections import Counter
from collections.abc import Callable, Collection, Iterable
from pathlib import PurePosixPath
from typing import Any

from sdlc_jobs._core import SEMVER

# How uv.lock records the package it locks from the checkout itself.
_ROOT_SOURCES = ({"editable": "."}, {"virtual": "."})
_CHANGELOG = "CHANGELOG.md"
_UNRELEASED = "## [Unreleased]"
# The Unreleased heading and its section, up to the next `## ` heading or the end.
_SECTION = re.compile(
    r"^(?P<head>## \[Unreleased\][ \t]*)$(?P<body>.*?)(?=^## |\Z)", re.MULTILINE | re.DOTALL
)
# Every `## [X]` heading's version and the body under it, up to the next `## `.
_SECTIONS = re.compile(r"^## \[(?P<version>[^\]]+)\][^\n]*$(?P<body>.*?)(?=^## |\Z)", re.M | re.S)
_ENTRY = re.compile(r"^[ \t]*[-*+][ \t]+\S.*$", re.MULTILINE)
# An entry with the indented lines it wraps onto.
_WRAPPED = re.compile(r"^[ \t]*[-*+][ \t]+\S.*(?:\n[ \t]+\S.*)*", re.MULTILINE)
# The newest released heading: the first `## [X.Y.Z]`, which Unreleased never matches.
_RELEASED = re.compile(r"^## \[(?P<version>[0-9]+\.[0-9]+\.[0-9]+)\]", re.MULTILINE)
# A package's literal `__version__`; one computed at import time states nothing here.
_DUNDER = re.compile(r"""^__version__\s*(?::\s*str\s*)?=\s*["'](?P<version>[^"']*)["']""", re.M)
# Where a package's `__version__` lives, as the constitution's R2 looks, and a
# package at the top of the tree.
PACKAGE_INITS = ("src/*/__init__.py", "*/__init__.py")
# A Containerfile's version LABEL, plain or OCI, on a LABEL line or on the
# continuation of one; the constitution's R2 reads Containerfiles with it too. A
# value an ARG fills in (`"${VERSION}"`) states nothing here.
CONTAINERFILE_VERSION = (
    r"^\s*(?:LABEL\s+)?(?:org\.opencontainers\.image\.)?version="
    r'"(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?)"'
)
_LABEL = re.compile(CONTAINERFILE_VERSION, re.MULTILINE)
# The Containerfile a release commit, which reads files only by name, can see.
_CONTAINERFILE = "Containerfile"
_LEADING_BLANKS = re.compile(r"\A\n(?:[ \t]*\n)*")
# Where a pull request's changelog entry lives, one file per change, and the
# sections a fragment may name, in the order a release lists them.
FRAGMENTS = "changelog.d"
KINDS = ("Added", "Changed", "Deprecated", "Removed", "Fixed", "Security")
# A `### Section` heading of a CHANGELOG section's body.
_KIND = re.compile(r"^### (?P<kind>[^\n]*?)[ \t]*$", re.MULTILINE)
_BULLET = re.compile(r"^[-*+][ \t]")
_HEADING_LINE = re.compile(r"^[ \t]*#{1,6}[ \t].*$", re.MULTILINE)
# package.json that is not JSON, or not an object. A named tuple, not PEP 758's
# bare list, which ruff's formatter writes and Gourmand's parser cannot read.
_NOT_JSON_OBJECT = (ValueError, AttributeError)


class ReleaseError(ValueError):
    """A release commit that cannot be made; the message is the refusal."""


def _lock_root(text: str) -> dict[str, Any] | None:
    """The package uv.lock locks from the checkout itself, or None; ValueError for two."""
    found = tomllib.loads(text).get("package") or []
    roots = [p for p in found if isinstance(p, dict) and p.get("source") in _ROOT_SOURCES]
    if len(roots) > 1:
        raise ValueError(f"{len(roots)} packages are locked from the checkout")
    return roots[0] if roots else None


def bump_lock(text: str, version: str) -> str | None:
    """uv.lock with its root package at `version`; None when it is already there or has no root.

    The root is the package uv locks from the checkout, `source = { editable = "." }`
    or `{ virtual = "." }`, found by that and never by name: gatehouse's distribution
    is gatehouse-crunchtools. A root with `dynamic = ["version"]` is locked with no
    version line (ashigaru), so it has nothing to move. Raises ValueError for a lock
    that cannot be edited safely.
    """
    root = _lock_root(text)
    if root is None or root.get("version") in {None, version}:
        return None
    name, old = (re.escape(str(root.get(key))) for key in ("name", "version"))
    entry = re.compile(
        rf'^(\[\[package\]\]\nname = "{name}"\nversion = "){old}'
        rf'("\nsource = \{{ (?:editable|virtual) = "\." \}}\n)',
        re.MULTILINE,
    )
    bumped, count = entry.subn(rf"\g<1>{version}\g<2>", text)
    if count != 1:
        raise ValueError(f"the entry for {root.get('name')!r} is not laid out as uv writes it")
    return bumped


def _triple(version: str) -> tuple[int, int, int]:
    a, b, c = version.split(".")
    return int(a), int(b), int(c)


def _safe_path(path: object) -> str | None:
    """`path` as a repo-relative POSIX path, or None when it is not one."""
    if not isinstance(path, str) or not path or "\\" in path:
        return None
    pure = PurePosixPath(path)
    if pure.is_absolute() or ".." in pure.parts or not pure.parts:
        return None
    return "/".join(pure.parts)


def _parse(read: Callable[[str], str | None], name: str) -> dict[str, Any] | None:
    """`name` parsed as TOML, or None when there is no such file."""
    text = read(name)
    if text is None:
        return None
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as err:
        raise ReleaseError(f"{name} does not parse: {err}") from err


def _hatch_path(doc: dict[str, Any]) -> str | None:
    """`[tool.hatch.version].path`, when it is a safe repo-relative path."""
    tool = doc.get("tool")
    hatch = tool.get("hatch") if isinstance(tool, dict) else None
    table = hatch.get("version") if isinstance(hatch, dict) else None
    return _safe_path(table.get("path")) if isinstance(table, dict) else None


def _project_edit(text: str, old: str, version: str) -> str:
    """pyproject.toml with `version = "OLD"` in the [project] table moved to `version`."""
    header = re.search(r"^\[project\][ \t]*(?:#.*)?$", text, re.MULTILINE)
    if header is None:
        raise ReleaseError("pyproject.toml has no [project] table laid out as written")
    nxt = re.compile(r"^\[", re.MULTILINE).search(text, header.end())
    end = nxt.start() if nxt else len(text)
    line = re.compile(rf'^version = "{re.escape(old)}"\s*$', re.MULTILINE)
    found = line.search(text, header.end(), end)
    if found is None:
        raise ReleaseError(f'pyproject.toml has no `version = "{old}"` line in [project]')
    return (
        text[: found.start()]
        + text[found.start() : found.end()].replace(old, version)
        + text[found.end() :]
    )


class NoVersionError(ReleaseError):
    """The tree states no version at all, as opposed to one that cannot be read."""


def stated_version(read: Callable[[str], str | None]) -> tuple[str, str]:
    """(where, version): the file the tree states its version in, and what it says.

    pyproject.toml's `[project].version`, as written, "0" included; else a hatch
    version file holding X.Y.Z; else, with no `[project]`, package.json's. Raises
    ReleaseError when the tree states none.
    """
    doc = _parse(read, "pyproject.toml")
    if doc is not None and isinstance(doc.get("project"), dict):
        project = doc["project"]
        stated = project.get("version")
        if isinstance(stated, str):
            return "pyproject.toml", stated
        dynamic = project.get("dynamic")
        path = _hatch_path(doc)
        if isinstance(dynamic, list) and "version" in dynamic and path is not None:
            held = (read(path) or "").strip()
            if SEMVER.fullmatch(held):
                return path, held
        raise NoVersionError("the tree states no version")
    text = read("package.json")
    if text is None:
        raise NoVersionError("the tree states no version")
    try:
        found = json.loads(text).get("version")
    except _NOT_JSON_OBJECT as err:
        raise ReleaseError(f"package.json does not parse: {err}") from err
    if not isinstance(found, str):
        raise NoVersionError("the tree states no version")
    return "package.json", found


def _current(read: Callable[[str], str | None], version: str) -> tuple[str, dict[str, str]]:
    """The version the tree states and the edit that moves it, as {path: new text}."""
    path, found = stated_version(read)
    if not SEMVER.fullmatch(found):
        raise ReleaseError(f"{path} states {found!r}, not X.Y.Z")
    text = read(path) or ""
    if path == "pyproject.toml":
        return found, {path: _project_edit(text, found, version)}
    if path != "package.json":
        return found, {path: version + text[len(text.rstrip()) :]}
    line = re.compile(rf'("version"\s*:\s*"){re.escape(found)}"')
    edited = line.sub(lambda m: f'{m.group(1)}{version}"', text, count=1)
    try:
        landed = json.loads(edited).get("version")
    except _NOT_JSON_OBJECT:
        landed = None
    if landed != version:
        raise ReleaseError('package.json has no top-level `"version": "OLD"` line to edit')
    return found, {"package.json": edited}


def _version_files(read: Callable[[str], str | None]) -> list[str]:
    """`[tool.sdlc] version-files`, read as `tool_sdlc` reads the table; each a safe path."""
    doc = _parse(read, "pyproject.toml")
    if doc is None:
        doc = _parse(read, "sdlc.toml") or {}
    table: object = (
        (doc.get("tool") or {}).get("sdlc") if isinstance(doc.get("tool"), dict) else None
    )
    listed = table.get("version-files", []) if isinstance(table, dict) else []
    if not isinstance(listed, list):
        raise ReleaseError("version-files is not a list")
    paths = [_safe_path(entry) for entry in listed]
    for entry, path in zip(listed, paths, strict=True):
        if path is None:
            raise ReleaseError(f"version-files names {entry!r}, not a repo-relative path")
    return [p for p in paths if p is not None]


def _token(old: str) -> re.Pattern[str]:
    """`old` as a whole version, not inside a longer one; a lone `v` may lead it."""
    return re.compile(
        r"(?:(?<![0-9A-Za-z.])|(?<=(?<![0-9A-Za-z])v))"
        + re.escape(old)
        + r"(?![0-9A-Za-z]|\.[0-9])"
    )


def fragment_paths(paths: Iterable[str]) -> list[str]:
    """The changelog fragments among a tree's `paths`, sorted: changelog.d/*.md but its README."""
    return sorted(
        path
        for path in set(paths)
        if (where := PurePosixPath(path)).parent == PurePosixPath(FRAGMENTS)
        and where.suffix == ".md"
        and where.name.lower() != "readme.md"
    )


def strays(paths: Iterable[str]) -> list[str]:
    """What under changelog.d is neither a fragment nor its README: never compiled, never shipped.

    `foo.MD`, `foo.markdown` or `x/foo.md` would sit there for ever, its entry
    in no release, so `check` refuses it.
    """
    taken = set(fragment_paths(paths))
    return sorted(
        p
        for p in set(paths)
        if p.startswith(f"{FRAGMENTS}/")
        and p not in taken
        and p.lower() != f"{FRAGMENTS}/readme.md"
    )


def fragment(path: str, text: str) -> tuple[str, str]:
    """A fragment's section and its entry, as bullet lines; ReleaseError when it is not one.

    The first non-blank line is the section, `### Fixed` or `Fixed`. Prose that is
    not a bullet becomes one, its later lines indented under it.
    """
    lines = text.strip().splitlines()
    named = lines[0].strip().lstrip("#").strip() if lines else ""
    kind = next((k for k in KINDS if k.lower() == named.lower()), None)
    if kind is None:
        raise ReleaseError(
            f"{path}'s first line is {named!r}; it names the section, one of {', '.join(KINDS)}"
        )
    body = "\n".join(line.rstrip() for line in lines[1:]).strip("\n")
    if not body.strip():
        raise ReleaseError(f"{path} names {kind} and holds no entry under it")
    # A heading would end the release's section early: `## [Unreleased]` inside
    # 1.0.1 cuts its body short and reads as a second Unreleased.
    heading = _HEADING_LINE.search(body)
    if heading:
        raise ReleaseError(f"{path} holds a heading, {heading[0].strip()!r}; an entry holds none")
    body = body.strip()
    if not _BULLET.match(body):
        first, *rest = body.splitlines()
        body = "\n".join([f"- {first}", *(f"  {r}" if r.strip() else "" for r in rest)])
    return kind, body


def fragments(
    read: Callable[[str], str | None], paths: Iterable[str]
) -> list[tuple[str, str, str]]:
    """Each fragment among `paths` as (path, section, entry), sorted by path."""
    found = []
    for path in fragment_paths(paths):
        text = read(path)
        if text is None:
            raise ReleaseError(f"{path} is not a file whose text can be read")
        found.append((path, *fragment(path, text)))
    return found


def _compiled(body: str, found: list[tuple[str, str, str]]) -> str:
    """Unreleased's `body` with each fragment's entry under its `### Section`, stripped.

    Sections come in Keep a Changelog's order, then any other a hand wrote, in
    its own; text above the first `###` stays first. The entries already there
    come before the fragments', which come in their files' order.
    """
    heads = list(_KIND.finditer(body))
    top = body[: heads[0].start() if heads else len(body)].strip()
    held: dict[str, list[str]] = {}
    for i, head in enumerate(heads):
        text = body[head.end() : heads[i + 1].start() if i + 1 < len(heads) else len(body)]
        held.setdefault(head["kind"], []).append(text.strip())
    for _path, kind, entry in found:
        held.setdefault(kind, []).append(entry)
    order = [k for k in KINDS if k in held] + [k for k in held if k not in KINDS]
    parts = [top] if top else []
    parts += [f"### {k}\n\n" + "\n".join(e for e in held[k] if e) for k in order]
    return "\n\n".join(p.rstrip() for p in parts)


def _changelog(
    text: str, version: str, today: str, found: list[tuple[str, str, str]], migrated: bool
) -> str:
    """CHANGELOG text with Unreleased and the fragments rolled into `version`.

    Unchanged when it already has that heading. `migrated`, a repo with a
    changelog.d, is told of fragments when there is nothing to release.
    """
    heading = f"## [{version}]"
    if re.search(rf"^{re.escape(heading)}( |$)", text, re.MULTILINE):
        return text
    m = _SECTION.search(text)
    if m is None:
        raise ReleaseError(f"{_CHANGELOG} has no {_UNRELEASED} heading")
    if not m["body"].strip() and not found:
        nor = f", nor a {FRAGMENTS}/*.md fragment" if migrated else ""
        raise ReleaseError(f"nothing under {_UNRELEASED} to release{nor}")
    body = _LEADING_BLANKS.sub("", m["body"])
    if found:
        rest = text[m.end() :]
        body = _compiled(body, found) + ("\n\n" if rest else "\n")
    return f"{text[: m.end('head')]}\n\n{heading} - {today}\n\n{body}{text[m.end() :]}"


def _relabel(text: str, old: str, version: str) -> tuple[str, int]:
    """`text` with each version LABEL that states `old` moved to `version`, and how many."""
    count = 0

    def move(m: re.Match[str]) -> str:
        nonlocal count
        if m[1] != old:
            return m[0]
        count += 1
        return m[0][: m.start(1) - m.start()] + version + m[0][m.end(1) - m.start() :]

    return _LABEL.sub(move, text), count


def _moved(
    read: Callable[[str], str | None], listed: list[str], old: str, version: str
) -> dict[str, str]:
    """The listed version files and uv.lock with `old` moved to `version`.

    A Containerfile labelled `old` that is not listed would be left behind,
    stale from the release on, so it is refused with the line that lists it.
    """
    if _CONTAINERFILE not in listed and old in _labels(read(_CONTAINERFILE)):
        raise ReleaseError(
            f"{_CONTAINERFILE} labels the image {old} but is not in [tool.sdlc] version-files, "
            f"so the release would leave it behind: {_listing(_CONTAINERFILE)}"
        )
    token, edits = _token(old), {}
    for path in listed:
        held = read(path)
        if held is None:
            raise ReleaseError(f"{path} is listed in version-files but does not exist")
        if PurePosixPath(path).name == _CONTAINERFILE:
            # Only its version LABELs: an ARG pinning another tool at `old` stays.
            moved, count = _relabel(held, old, version)
        else:
            moved, count = token.subn(version, held)
        if not count:
            raise ReleaseError(f"{path} does not carry {old}")
        edits[path] = moved
    lock = read("uv.lock")
    if lock is not None:
        try:
            bumped = bump_lock(lock, version)
        except (ValueError, KeyError) as err:
            raise ReleaseError(f"uv.lock cannot be brought to {version}: {err}") from err
        if bumped is not None:
            edits["uv.lock"] = bumped
    return edits


def release_edits(
    read: Callable[[str], str | None], version: str, today: str, paths: Iterable[str] = ()
) -> dict[str, str | None]:
    """The new text of every file the release of `version` changes, by repo-relative path.

    `read(path)` is a file's text at the commit, or None when there is none, and
    `paths` are the commit's files, of which only the fragments are read: each
    is compiled into the CHANGELOG and is None here, deleted by the release
    commit. A file that would not change is left out. Raises ReleaseError for
    each reason the commit cannot be made.
    """
    if not SEMVER.fullmatch(version):
        raise ReleaseError(f"not X.Y.Z: {version}")
    old, moves = _current(read, version)
    edits: dict[str, str | None] = {**moves} if old != version else {}
    if _triple(version) < _triple(old):
        raise ReleaseError(f"{version} is older than {old}")
    listed = _version_files(read)
    if old != version:
        edits |= _moved(read, listed, old, version)
    log = read(_CHANGELOG)
    if log is None:
        raise ReleaseError(f"no {_CHANGELOG}")
    paths = list(paths)
    found = fragments(read, paths)
    migrated = any(p.startswith(f"{FRAGMENTS}/") for p in paths)
    rolled = _changelog(log, version, today, found, migrated)
    if rolled == log and found:
        # Released already, by a hand: a fragment left now ships again in the next.
        raise ReleaseError(
            f"{_CHANGELOG} already has {version}, and {', '.join(p for p, _, _ in found)} "
            f"would ship again in the next release: compile and delete them in this one"
        )
    if rolled == log:
        return edits
    return {**edits, _CHANGELOG: rolled, **dict.fromkeys(path for path, _, _ in found)}


def released(text: str) -> str | None:
    """The newest released version a CHANGELOG's headings name, or None."""
    m = _RELEASED.search(text)
    return None if m is None else m["version"]


def _wrapped(text: str) -> list[str]:
    """Each entry in `text`, its wrapped lines joined on by single spaces."""
    return [" ".join(line.strip() for line in e.splitlines()) for e in _WRAPPED.findall(text)]


def pending(read: Callable[[str], str | None], paths: Iterable[str]) -> dict[str, list[str]]:
    """What the next release ships, by section: Unreleased's entries, then each fragment's.

    Raises ReleaseError for a fragment that is not one, as release_edits would.
    """
    m = _SECTION.search(read(_CHANGELOG) or "")
    body = m["body"] if m else ""
    heads = list(_KIND.finditer(body))
    held: dict[str, list[str]] = {}
    for i, head in enumerate(heads):
        text = body[head.end() : heads[i + 1].start() if i + 1 < len(heads) else len(body)]
        held.setdefault(head["kind"], []).extend(_wrapped(text))
    for _path, kind, entry in fragments(read, paths):
        held.setdefault(kind, []).extend(_wrapped(entry))
    return held


def _labels(text: str | None) -> set[str]:
    """The versions a Containerfile's LABELs state."""
    return {m[1] for m in _LABEL.finditer(text or "")}


def _listing(path: str) -> str:
    """The one-line fix for a version file `write` does not move."""
    return f'add "{path}" to [tool.sdlc] version-files so the release commit moves it'


def _stale_labels(
    read: Callable[[str], str | None], containerfiles: list[str], where: str, stated: str
) -> list[str]:
    """Each LABEL of `containerfiles` that is not `stated`, with the fix when unlisted."""
    try:
        listed = _version_files(read) if containerfiles else []
    except ReleaseError:
        listed = []  # `disagreements` says so, once
    return [
        f"{path} labels the image {label}, {where} says {stated!r}"
        + ("" if path in listed else f": {_listing(path)}")
        for path in containerfiles
        for label in sorted(_labels(read(path)) - {stated})
    ]


def disagreements(
    read: Callable[[str], str | None], packages: Iterable[str], containerfiles: Iterable[str] = ()
) -> list[str]:
    """Each place the tree's version strings disagree, one sentence each; [] when they agree.

    The version the tree states (`stated_version`) must be the CHANGELOG's newest
    `## [X.Y.Z]`, once it has one: a pyproject.toml at "0" beside a released
    CHANGELOG is the release `write` refused. Each of `packages` (paths, read
    through `read`) that sets a literal `__version__` must say the same, and each
    file `[tool.sdlc] version-files` lists must carry it. So must each version
    LABEL of `containerfiles`, as the constitution's R2 asks; one that is not
    listed is told to be. A tree that states no version, or a CHANGELOG with no
    release yet, has nothing to agree with.
    """
    try:
        where, stated = stated_version(read)
    except NoVersionError:
        return []
    except ReleaseError as err:
        return [str(err)]
    found = []
    released = _RELEASED.search(read(_CHANGELOG) or "")
    if released and stated != released["version"]:
        found.append(
            f"{where} says {stated!r}, and {_CHANGELOG}'s newest release is "
            f"{released['version']}: they move together, in the release commit"
        )
    for path in packages:
        dunder = _DUNDER.search(read(path) or "")
        if dunder and dunder["version"] != stated:
            found.append(f"{path} says __version__ {dunder['version']!r}, {where} says {stated!r}")
    found += _stale_labels(read, list(containerfiles), where, stated)
    if not SEMVER.fullmatch(stated):
        return found
    try:
        listed = _version_files(read)
    except ReleaseError as err:
        return [*found, str(err)]
    token = _token(stated)
    for path in listed:
        held = read(path)
        if held is None or not token.search(held):
            what = "does not exist" if held is None else f"does not carry {stated}"
            found.append(f"{path}, in [tool.sdlc] version-files, {what}, as {where} does")
    return found


def message(version: str, paths: Iterable[str]) -> str:
    """The release commit's message: its subject, then one sentence on what moved."""
    paths = list(paths)
    compiled = fragment_paths(paths)
    moved = sorted(p for p in paths if p != _CHANGELOG and p not in compiled)
    rolled = f"Unreleased and {len(compiled)} {FRAGMENTS} fragments" if compiled else "Unreleased"
    if not moved:
        return f"chore(release): {version}\n\nRoll {rolled} into {version}.\n"
    names = moved[0] if len(moved) == 1 else f"{', '.join(moved[:-1])} and {moved[-1]}"
    return (
        f"chore(release): {version}\n\n"
        f"Roll {rolled} into {version} and move the version strings in {names}.\n"
    )


def unreleased_entries(text: str) -> list[str] | None:
    """The bullet lines under `## [Unreleased]`, stripped; None when there is no such heading."""
    m = _SECTION.search(text)
    return None if m is None else [e.strip() for e in _ENTRY.findall(m["body"])]


def _entries(text: str) -> dict[str, Counter[str]]:
    """Each released section's bullet lines, stripped, by the version in its heading."""
    return {
        m["version"]: Counter(e.strip() for e in _ENTRY.findall(m["body"]))
        for m in _SECTIONS.finditer(text)
        if SEMVER.fullmatch(m["version"])
    }


def frozen_additions(old: str, new: str, tagged: Collection[str]) -> dict[str, list[str]]:
    """The entries `new` adds to a tagged section of `old`'s CHANGELOG, by version.

    A section is frozen once `tagged` (versions, no `v`) holds its version. Only
    a section that gained entries counts, so a typo fixed in place is not an
    addition; its added entries are the bullets `old` did not have there. This
    reads the diff alone and never asks which commit an older entry came from.
    """
    before, after = _entries(old), _entries(new)
    found = {}
    for version, held in after.items():
        was = before.get(version, Counter())
        if version in tagged and held.total() > was.total():
            found[version] = list((held - was).elements())
    return found
