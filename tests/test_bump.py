#!/usr/bin/env python3
"""The release commit's file contents: which files move, to what, and each refusal.

`release_edits` only computes text, so each case hands it a dict of files and
reads back the edits. The shapes are the real ones: trentina (pyproject,
uv.lock, a server.json with two versions, a module with unrelated X.Y.Z strings),
ashigaru (a hatch VERSION file) and a Node repo (package.json).
"""

from __future__ import annotations

import json
import sys
import tomllib

from fake_github import check, finish
from sdlc_root import ROOT

from sdlc_jobs._bump import (
    ReleaseError,
    bump_lock,
    disagreements,
    fragment,
    fragment_paths,
    frozen_additions,
    message,
    pending,
    release_edits,
    released,
    strays,
)

TODAY = "2026-11-28"
TWICE = 2
LOCK = (
    'version = 1\n\n[[package]]\nname = "trentina"\nversion = "6.32.0"\n'
    'source = { editable = "." }\n\n[[package]]\nname = "other"\nversion = "6.32.0"\n'
    'source = { registry = "https://pypi.org/simple" }\n'
)
PYPROJECT = (
    '[project]\nname = "trentina"\nversion = "6.32.0"\n\n[tool.sdlc]\n'
    'version-files = ["server.json", "src/trentina/__init__.py"]\n\n'
    '[tool.other]\nversion = "6.32.0"\n'
)
SERVER = (
    '{\n  "version": "6.32.0",\n  "packages": [{"version": "6.32.0"}],\n  "ip": "127.0.0.1"\n}\n'
)
INIT = '# bound to 127.0.0.1, see 1.2.3 and 0.1.0\n__version__ = "6.32.0"\n'
LOG = (
    "# Changelog\n\nIntro text.\n\n## [Unreleased]\n\n### Security\n\n- fix\n\n"
    "## [6.32.0] - 2026-11-01\n\n- old\n"
)


def trentina() -> dict[str, str]:
    return {
        "pyproject.toml": PYPROJECT,
        "uv.lock": LOCK,
        "server.json": SERVER,
        "src/trentina/__init__.py": INIT,
        "CHANGELOG.md": LOG,
    }


def edits(files: dict[str, str], version: str = "6.33.0") -> dict[str, str]:
    return release_edits(files.get, version, TODAY)


def refusal(files: dict[str, str], version: str = "6.33.0") -> str | None:
    try:
        release_edits(files.get, version, TODAY)
    except ReleaseError as err:
        return str(err)
    return None


got = edits(trentina())
check(
    "trentina: exactly the five files move",
    sorted(got)
    == ["CHANGELOG.md", "pyproject.toml", "server.json", "src/trentina/__init__.py", "uv.lock"],
    str(sorted(got)),
)
check(
    "trentina: pyproject moves [project] only",
    got["pyproject.toml"] == PYPROJECT.replace('version = "6.32.0"', 'version = "6.33.0"', 1),
)
check("trentina: both server.json versions move", got["server.json"].count("6.33.0") == TWICE)
check(
    "trentina: __init__ keeps its other version strings",
    got["src/trentina/__init__.py"]
    == '# bound to 127.0.0.1, see 1.2.3 and 0.1.0\n__version__ = "6.33.0"\n',
)
check(
    "trentina: uv.lock moves the root only",
    got["uv.lock"].count("6.33.0") == 1 and got["uv.lock"].count("6.32.0") == 1,
)
check(
    "trentina: CHANGELOG gains the heading under Unreleased",
    got["CHANGELOG.md"]
    == LOG.replace("## [Unreleased]\n\n", "## [Unreleased]\n\n## [6.33.0] - 2026-11-28\n\n"),
    got["CHANGELOG.md"],
)

hatch = {
    "pyproject.toml": (
        '[project]\nname = "ashigaru"\ndynamic = ["version"]\n\n'
        '[tool.hatch.version]\npath = "src/ashigaru/VERSION"\n'
    ),
    "src/ashigaru/VERSION": "1.4.0\n",
    "uv.lock": 'version = 1\n\n[[package]]\nname = "ashigaru"\nsource = { editable = "." }\n',
    "CHANGELOG.md": "## [Unreleased]\n\n- x\n",
}
got = edits(hatch, "1.5.0")
check(
    "hatch: the VERSION file moves with its newline, uv.lock does not",
    got["src/ashigaru/VERSION"] == "1.5.0\n"
    and sorted(got) == ["CHANGELOG.md", "src/ashigaru/VERSION"],
    str(sorted(got)),
)
got = edits({**hatch, "src/ashigaru/VERSION": "1.4.0"}, "1.5.0")
check("hatch: no trailing newline stays none", got["src/ashigaru/VERSION"] == "1.5.0")
check(
    "hatch: an unsafe path states no version",
    refusal({**hatch, "pyproject.toml": hatch["pyproject.toml"].replace("src/ashigaru", "../x")})
    == "the tree states no version",
)

node = {
    "package.json": '{\n  "name": "n",\n  "version": "2.0.0",\n  "x": {"version": "2.0.0"}\n}\n',
    "pyproject.toml": "[tool.sdlc]\nversion-files = []\n",
    "CHANGELOG.md": "## [Unreleased]\n\n- x\n",
}
got = edits(node, "2.1.0")
check(
    "package.json: the first version moves, formatting kept",
    got["package.json"]
    == node["package.json"].replace('"version": "2.0.0"', '"version": "2.1.0"', 1),
    got["package.json"],
)
check(
    "package.json: a nested version before the top-level one is refused",
    refusal({**node, "package.json": '{"a": {"version": "2.0.0"}, "version": "2.0.0"}'}, "2.1.0")
    is not None,
)
check(
    "package.json: unparsable is refused",
    "package.json does not parse" in (refusal({**node, "package.json": "{"}, "2.1.0") or ""),
)

check(
    "pyproject at 0: the release is refused, not a crash",
    refusal({**trentina(), "pyproject.toml": PYPROJECT.replace('"6.32.0"', '"0"', 1)})
    == "pyproject.toml states '0', not X.Y.Z",
)

# disagreements: what `check` asks of every pull request
INITS = ["src/trentina/__init__.py"]
check("agree: trentina as released", disagreements(trentina().get, INITS) == [])
zero = {**trentina(), "pyproject.toml": PYPROJECT.replace('version = "6.32.0"', 'version = "0"', 1)}
found = disagreements(zero.get, INITS)
check(
    "disagree: pyproject at 0 beside a released CHANGELOG",
    found[0].startswith("pyproject.toml says '0', and CHANGELOG.md's newest release is 6.32.0"),
    str(found),
)
check(
    "disagree: and the __version__ that kept 6.32.0",
    found[1:] == ["src/trentina/__init__.py says __version__ '6.32.0', pyproject.toml says '0'"],
    str(found),
)
unreleased = {**zero, "CHANGELOG.md": "## [Unreleased]\n\n- x\n"}
unreleased.pop("src/trentina/__init__.py")
check("agree: a 0 never released agrees with nothing", disagreements(unreleased.get, []) == [])
stale = {**trentina(), "src/trentina/__init__.py": "__version__: str = '6.31.0'\n"}
check(
    "disagree: a stale __version__, annotated and single-quoted",
    disagreements(stale.get, INITS)
    == [
        "src/trentina/__init__.py says __version__ '6.31.0', pyproject.toml says '6.32.0'",
        "src/trentina/__init__.py, in [tool.sdlc] version-files, does not carry 6.32.0, "
        "as pyproject.toml does",
    ],
    str(disagreements(stale.get, INITS)),
)
computed = {**trentina(), "src/trentina/__init__.py": "__version__ = version('trentina')\n"}
computed["pyproject.toml"] = PYPROJECT.replace(', "src/trentina/__init__.py"', "")
check("agree: a computed __version__ states nothing", disagreements(computed.get, INITS) == [])
ahead = {**trentina(), "pyproject.toml": PYPROJECT.replace('"6.32.0"', '"6.33.0"', 1)}
check(
    "disagree: a version moved without its CHANGELOG heading",
    any(
        "says '6.33.0', and CHANGELOG.md's newest release is 6.32.0" in f
        for f in disagreements(ahead.get, [])
    ),
)
no_server = trentina()
no_server.pop("server.json")
check(
    "disagree: a listed version file that is gone",
    disagreements(no_server.get, INITS)
    == ["server.json, in [tool.sdlc] version-files, does not exist, as pyproject.toml does"],
)
check(
    "agree: hatch and package.json trees as released",
    disagreements({**hatch, "CHANGELOG.md": "## [Unreleased]\n\n## [1.4.0]\n"}.get, [])
    == disagreements({**node, "CHANGELOG.md": "## [2.0.0] - 2026-01-01\n"}.get, [])
    == [],
)
check("agree: a tree that states no version", disagreements({"CHANGELOG.md": LOG}.get, []) == [])
unreadable = disagreements({"package.json": "{not json", "CHANGELOG.md": LOG}.get, [])
check(
    "disagree: a version that cannot be read is a finding, not an absence",
    len(unreadable) == 1 and unreadable[0].startswith("package.json does not parse"),
)

# a2148: a Containerfile's version LABEL, as the constitution's R2 reads it
CF = ["Containerfile"]
labelled = {
    **trentina(),
    "Containerfile": (
        'FROM x\nLABEL version="6.32.0"\nLABEL org.opencontainers.image.version="6.32.0"\n'
    ),
}
check("agree: a Containerfile labelled as released", disagreements(labelled.get, INITS, CF) == [])
stale_label = {
    **labelled,
    "Containerfile": labelled["Containerfile"].replace('"6.32.0"', '"6.31.0"'),
}
check(
    "disagree: a stale LABEL, with the line that lists it",
    disagreements(stale_label.get, INITS, CF)
    == [
        "Containerfile labels the image 6.31.0, pyproject.toml says '6.32.0': "
        'add "Containerfile" to [tool.sdlc] version-files so the release commit moves it'
    ],
    str(disagreements(stale_label.get, INITS, CF)),
)
oci_only = {
    **labelled,
    "Containerfile": (
        'FROM x\nLABEL version="6.32.0" \\\n      org.opencontainers.image.version="6.31.0"\n'
    ),
    "pyproject.toml": PYPROJECT.replace('"server.json"', '"server.json", "Containerfile"'),
}
check(
    "disagree: a stale OCI label on a continuation line, already listed",
    disagreements(oci_only.get, INITS, CF)
    == ["Containerfile labels the image 6.31.0, pyproject.toml says '6.32.0'"],
    str(disagreements(oci_only.get, INITS, CF)),
)
check(
    "agree: a LABEL an ARG fills in states nothing",
    disagreements({**labelled, "Containerfile": 'LABEL version="${V}"\n'}.get, INITS, CF) == [],
)
check(
    "disagree: a stale prerelease LABEL with hyphens and build metadata",
    disagreements({**labelled, "Containerfile": 'LABEL version="6.32.0-rc-1+b.2"\n'}.get, INITS, CF)
    == [
        "Containerfile labels the image 6.32.0-rc-1+b.2, pyproject.toml says '6.32.0': "
        'add "Containerfile" to [tool.sdlc] version-files so the release commit moves it'
    ],
)
bad_listing = dict(stale_label)
bad_listing["pyproject.toml"] = PYPROJECT.replace(
    'version-files = ["server.json", "src/trentina/__init__.py"]', 'version-files = "Containerfile"'
)
check(
    "disagree: a version-files that is no list is said once, the LABEL with its fix",
    disagreements(bad_listing.get, INITS, CF)
    == [
        "Containerfile labels the image 6.31.0, pyproject.toml says '6.32.0': "
        'add "Containerfile" to [tool.sdlc] version-files so the release commit moves it',
        "version-files is not a list",
    ],
    str(disagreements(bad_listing.get, INITS, CF)),
)
check(
    "agree: Containerfiles not asked about are not read",
    disagreements(stale_label.get, INITS) == [],
)
check(
    "release: an unlisted Containerfile labelled the old version is refused",
    refusal(labelled)
    == "Containerfile labels the image 6.32.0 but is not in [tool.sdlc] version-files, so the "
    'release would leave it behind: add "Containerfile" to [tool.sdlc] version-files so the '
    "release commit moves it",
    str(refusal(labelled)),
)
got = edits(oci_only)
check(
    "release: a listed Containerfile moves with the rest",
    got["Containerfile"].count("6.33.0") == 1 and "6.31.0" in got["Containerfile"],
    str(got.get("Containerfile")),
)
pinned = edits(
    {
        **oci_only,
        "Containerfile": "ARG TOOL_VERSION=6.32.0\nFROM x:6.32.0\n" + oci_only["Containerfile"],
    }
)["Containerfile"]
check(
    "release: a listed Containerfile moves its LABELs, not another pin at the old version (a2444)",
    pinned.startswith("ARG TOOL_VERSION=6.32.0\nFROM x:6.32.0\n") and pinned.count("6.33.0") == 1,
    pinned,
)
check(
    "release: an unlisted Containerfile with another label is not this rule's",
    "Containerfile" not in edits({**labelled, "Containerfile": 'LABEL version="1.0.0"\n'}),
)

same = edits(trentina(), "6.32.0")
check("same version: only the CHANGELOG, which has the heading already", same == {})
same = edits(
    {**trentina(), "CHANGELOG.md": LOG.replace("## [6.32.0] - 2026-11-01\n", "")}, "6.32.0"
)
check("same version: only the CHANGELOG moves", sorted(same) == ["CHANGELOG.md"], str(sorted(same)))

heading = LOG.replace("## [Unreleased]\n\n", "## [Unreleased]\n\n## [6.33.0]\n\n")
check(
    "CHANGELOG with the heading is left alone",
    "CHANGELOG.md" not in edits({**trentina(), "CHANGELOG.md": heading}),
)
check(
    "CHANGELOG: a longer version is not the heading",
    "CHANGELOG.md" in edits({**trentina(), "CHANGELOG.md": LOG.replace("6.32.0", "6.33.01")}),
)
tight = "## [Unreleased]  \n- a\n"
check(
    "CHANGELOG: no trailing newline and tight text survive",
    edits({**node, "CHANGELOG.md": tight.rstrip("\n")}, "2.1.0")["CHANGELOG.md"]
    == "## [Unreleased]  \n\n## [2.1.0] - 2026-11-28\n\n- a",
)

check("refuse: bad version", refusal(trentina(), "06.33.0") == "not X.Y.Z: 06.33.0")
check("refuse: older version", refusal(trentina(), "6.31.9") == "6.31.9 is older than 6.32.0")
check("refuse: no version", refusal({"CHANGELOG.md": LOG}) == "the tree states no version")
check(
    "refuse: pyproject without a version",
    refusal({"pyproject.toml": '[project]\nname = "x"\n', "CHANGELOG.md": LOG})
    == "the tree states no version",
)
check(
    "refuse: unparsable pyproject",
    "pyproject.toml does not parse" in (refusal({"pyproject.toml": "[project"}) or ""),
)
check(
    "refuse: empty Unreleased",
    refusal({**trentina(), "CHANGELOG.md": "## [Unreleased]\n\n\n## [6.32.0]\n- a\n"})
    == "nothing under ## [Unreleased] to release",
)
# Changelog fragments (a2408): each pull request's entry in a file of its own.
EMPTY_LOG = "# Changelog\n\n## [Unreleased]\n\n## [6.32.0] - 2026-11-01\n\n- old\n"
FRAGS = {
    "changelog.d/a2400.md": "Fixed\n\n- the squash lands under Unreleased (a2400)\n",
    "changelog.d/b-slug.md": "### Added\nchangelog fragments,\nso no two PRs share a line\n",
    "changelog.d/README.md": "How to write one.\n",
}


def fragmented(log: str = EMPTY_LOG, frags: dict[str, str] = FRAGS) -> dict[str, str]:
    return {**trentina(), "CHANGELOG.md": log, **frags}


files = fragmented()
got = release_edits(files.get, "6.33.0", TODAY, files)
check(
    "fragments: each one is deleted, the README kept",
    {k for k, v in got.items() if v is None} == {"changelog.d/a2400.md", "changelog.d/b-slug.md"},
    got,
)
check(
    "fragments: compiled under the version, Added before Fixed, prose made a bullet",
    got["CHANGELOG.md"] == "# Changelog\n\n## [Unreleased]\n\n## [6.33.0] - 2026-11-28\n\n"
    "### Added\n\n- changelog fragments,\n  so no two PRs share a line\n\n"
    "### Fixed\n\n- the squash lands under Unreleased (a2400)\n\n"
    "## [6.32.0] - 2026-11-01\n\n- old\n",
    got["CHANGELOG.md"],
)
check(
    "fragments: the version strings move as before",
    {k for k, v in got.items() if v is not None} == set(edits(trentina())),
    sorted(got),
)
files = fragmented(LOG, {"changelog.d/x.md": "Security\n- second fix\n"})
check(
    "fragments: merged with a hand's Unreleased entries, which come first",
    "### Security\n\n- fix\n- second fix\n\n## [6.32.0]"
    in str(release_edits(files.get, "6.33.0", TODAY, files)["CHANGELOG.md"]),
)
hand = "## [Unreleased]\n\nA note.\n\n### Notes\n\n- n\n\n### Fixed\n\n- f\n"
files = fragmented(hand, {"changelog.d/x.md": "Added\n- a\n"})
check(
    "fragments: text above the sections stays first, a hand's own section last",
    release_edits(files.get, "6.33.0", TODAY, files)["CHANGELOG.md"]
    == "## [Unreleased]\n\n## [6.33.0] - 2026-11-28\n\nA note.\n\n### Added\n\n- a\n\n"
    "### Fixed\n\n- f\n\n### Notes\n\n- n\n",
)
files = fragmented()
check(
    "fragments: the order of the listing does not matter",
    release_edits(files.get, "6.33.0", TODAY, reversed(list(files)))
    == release_edits(files.get, "6.33.0", TODAY, files),
)
check(
    "fragments: only changelog.d/*.md, never deeper, never its README",
    fragment_paths(
        [
            "changelog.d/a.md",
            "changelog.d/README.md",
            "changelog.d/x/b.md",
            "changelog.d/c.txt",
            "docs/changelog.d/d.md",
            "CHANGELOG.md",
        ]
    )
    == ["changelog.d/a.md"],
)
for text, why in (
    ("Fixes\n- a\n", "names the section"),
    ("- a fix with no section\n", "names the section"),
    ("Fixed\n\n\n", "holds no entry"),
    ("", "names the section"),
):
    try:
        fragment("changelog.d/x.md", text)
        said = ""
    except ReleaseError as err:
        said = str(err)
    check(f"fragments: refused, {why}: {text!r}", "changelog.d/x.md" in said and why in said, said)
check("fragments: a section in any case", fragment("f.md", "fixed\n- a") == ("Fixed", "- a"))
files = fragmented(EMPTY_LOG, {"changelog.d/README.md": "How.\n"})
try:
    release_edits(files.get, "6.33.0", TODAY, files)
    said = ""
except ReleaseError as err:
    said = str(err)
check(
    "refuse: empty Unreleased and no fragment",
    said == "nothing under ## [Unreleased] to release, nor a changelog.d/*.md fragment",
    said,
)
files = fragmented(EMPTY_LOG, {"changelog.d/a.md": "Fixed\n- a\n"})
check(
    "fragments: one fragment is enough to release",
    "- a" in str(release_edits(files.get, "6.33.0", TODAY, files)["CHANGELOG.md"]),
)
files = fragmented(EMPTY_LOG.replace("## [Unreleased]\n", "## [Unreleased]\n\n## [6.33.0]\n"))
try:
    release_edits(files.get, "6.33.0", TODAY, files)
    said = ""
except ReleaseError as err:
    said = str(err)
check(
    "fragments: a CHANGELOG already at the version, fragments still there, is refused",
    "already has 6.33.0" in said and "would ship again" in said,
    said,
)
for body in ("- f\n## [Unreleased]\n### Added\n- x", "- f\n# Title", "### Added\n- x"):
    try:
        fragment("changelog.d/x.md", f"Fixed\n{body}\n")
        said = ""
    except ReleaseError as err:
        said = str(err)
    check(
        f"fragments: a heading in the entry is refused: {body!r}", "holds a heading" in said, said
    )
check(
    "fragments: near-misses are strays, the README and fragments are not",
    strays(
        [
            "changelog.d/a.md",
            "changelog.d/README.md",
            "changelog.d/foo.MD",
            "changelog.d/foo.markdown",
            "changelog.d/x/foo.md",
            "CHANGELOG.md",
        ]
    )
    == ["changelog.d/foo.MD", "changelog.d/foo.markdown", "changelog.d/x/foo.md"],
)
check(
    "fragments: the commit message says they were rolled",
    message("6.33.0", ["CHANGELOG.md", "changelog.d/a.md", "changelog.d/b.md", "pyproject.toml"])
    == "chore(release): 6.33.0\n\nRoll Unreleased and 2 changelog.d fragments into 6.33.0 "
    "and move the version strings in pyproject.toml.\n",
)

check(
    "refuse: no Unreleased heading",
    refusal({**trentina(), "CHANGELOG.md": "## [6.32.0]\n"})
    == "CHANGELOG.md has no ## [Unreleased] heading",
)
check(
    "refuse: no CHANGELOG",
    refusal({k: v for k, v in trentina().items() if k != "CHANGELOG.md"}) == "no CHANGELOG.md",
)
check(
    "refuse: a listed file is missing",
    "server.json" in (refusal({k: v for k, v in trentina().items() if k != "server.json"}) or ""),
)
check(
    "refuse: a listed file lacks the old version",
    refusal({**trentina(), "server.json": '{"version": "1.0.0"}'})
    == "server.json does not carry 6.32.0",
)
for bad in ('"/etc/passwd"', '"../x"', '"a\\\\b"', "3"):
    files = trentina()
    files["pyproject.toml"] = PYPROJECT.replace(
        '["server.json", "src/trentina/__init__.py"]', f"[{bad}]"
    )
    check(
        f"refuse: unsafe version-files entry {bad}",
        "not a repo-relative path" in (refusal(files) or ""),
    )
check(
    "refuse: version-files not a list",
    "not a list"
    in (
        refusal(
            {
                **trentina(),
                "pyproject.toml": PYPROJECT.replace(
                    '["server.json", "src/trentina/__init__.py"]', '"x"'
                ),
            }
        )
        or ""
    ),
)
check(
    "refuse: a lock that cannot be edited",
    "uv.lock cannot be brought to 6.33.0"
    in (refusal({**trentina(), "uv.lock": "not = [toml"}) or ""),
)
check(
    "sdlc.toml carries version-files when there is no pyproject",
    edits(
        {
            "package.json": '{"version": "1.0.0"}',
            "sdlc.toml": '[tool.sdlc]\nversion-files = ["v.txt"]\n',
            "v.txt": "v1.0.0",
            "CHANGELOG.md": "## [Unreleased]\n- a\n",
        },
        "1.1.0",
    )["v.txt"]
    == "v1.1.0",
)

# Whole tokens only: 6.32.0 is the version, 16.32.0 and 6.32.01 and 6.32.0.1 are not.
body = '16.32.0 6.32.01 6.32.0.1 1.6.32.0 x6.32.0 "6.32.0" v6.32.0 6.32.0, 6.32.0.\n'
files = {**trentina(), "server.json": body}
files["pyproject.toml"] = PYPROJECT.replace(
    '["server.json", "src/trentina/__init__.py"]', '["server.json"]'
)
check(
    "tokens: only whole versions move",
    edits(files)["server.json"]
    == '16.32.0 6.32.01 6.32.0.1 1.6.32.0 x6.32.0 "6.33.0" v6.33.0 6.33.0, 6.33.0.\n',
    edits(files)["server.json"],
)
check(
    "tokens: the real server.json is valid JSON after",
    json.loads(got_json := edits(trentina())["server.json"])["version"] == "6.33.0",
    got_json,
)

check("lock: bump_lock is the one _release uses", bump_lock(LOCK, "6.32.0") is None)

check(
    "message: three files, sorted, CHANGELOG left out",
    message("6.33.0", ["uv.lock", "CHANGELOG.md", "pyproject.toml", "server.json"])
    == "chore(release): 6.33.0\n\nRoll Unreleased into 6.33.0 and move the version strings in "
    "pyproject.toml, server.json and uv.lock.\n",
)
check(
    "message: one file",
    message("1.0.0", ["a", "CHANGELOG.md"])
    == "chore(release): 1.0.0\n\nRoll Unreleased into 1.0.0 and move the version strings in a.\n",
)
check(
    "message: two files",
    message("1.0.0", ["b", "a"]).endswith("in a and b.\n"),
)
check(
    "message: only the CHANGELOG",
    message("1.0.0", ["CHANGELOG.md"]) == "chore(release): 1.0.0\n\nRoll Unreleased into 1.0.0.\n",
)


def _log(*sections: str) -> str:
    return "# Changelog\n\n## [Unreleased]\n\n" + "".join(sections)


FROZEN_OLD = _log("## [6.33.0] - 2026-11-28\n\n### Fixed\n\n- one (#1)\n\n")
FROZEN_NEW = _log("## [6.33.0] - 2026-11-28\n\n### Fixed\n\n- one (#1)\n- fix (#979)\n\n")
check(
    "frozen: entry moved into a tagged section",
    frozen_additions(FROZEN_OLD, FROZEN_NEW, {"6.33.0"}) == {"6.33.0": ["- fix (#979)"]},
)
check(
    "frozen: same change, version not tagged", frozen_additions(FROZEN_OLD, FROZEN_NEW, set()) == {}
)
check(
    "frozen: new section for an untagged version",
    frozen_additions(
        FROZEN_OLD, _log("## [6.34.0] - 2026-11-29\n\n- a\n\n" + FROZEN_OLD[27:]), {"6.33.0"}
    )
    == {},
)
check(
    "frozen: reworded in place",
    frozen_additions(FROZEN_OLD, FROZEN_OLD.replace("- one (#1)", "- uno (#1)"), {"6.33.0"}) == {},
)
check(
    "frozen: reword plus an added entry",
    frozen_additions(FROZEN_OLD, FROZEN_NEW.replace("- one (#1)", "- uno (#1)"), {"6.33.0"})
    == {"6.33.0": ["- uno (#1)", "- fix (#979)"]},
)
check(
    "frozen: entries added to Unreleased",
    frozen_additions(
        FROZEN_OLD, FROZEN_OLD.replace("[Unreleased]\n\n", "[Unreleased]\n\n- new\n\n"), {"6.33.0"}
    )
    == {},
)
check(
    "frozen: duplicate of an existing bullet",
    frozen_additions(
        FROZEN_OLD, FROZEN_OLD.replace("- one (#1)\n", "- one (#1)\n- one (#1)\n"), {"6.33.0"}
    )
    == {"6.33.0": ["- one (#1)"]},
)
check(
    "frozen: star and indented bullets",
    frozen_additions(
        FROZEN_OLD,
        FROZEN_OLD.replace("- one (#1)\n", "- one (#1)\n* star\n  - nested\n"),
        {"6.33.0"},
    )
    == {"6.33.0": ["* star", "- nested"]},
)
check(
    "frozen: tagged section absent from old",
    frozen_additions(_log(), FROZEN_NEW, {"6.33.0"}) == {"6.33.0": ["- one (#1)", "- fix (#979)"]},
)
check("frozen: identical texts", frozen_additions(FROZEN_NEW, FROZEN_NEW, {"6.33.0"}) == {})

# sdlc's own tree: its version-files are the locations a release moves by hand
# (0.21.0's commit), and only the version lines change in each.
own = {
    path: (ROOT / path).read_text()
    for path in ("pyproject.toml", "uv.lock", "Containerfile", "IMAGE_TAG")
}
own["CHANGELOG.md"] = LOG
current = tomllib.loads(own["pyproject.toml"])["project"]["version"]
major, minor, _ = current.split(".")
following = f"{major}.{int(minor) + 1}.0"
own_edits = release_edits(own.get, following, TODAY)
check(
    "own tree: every version location moves",
    set(own_edits) == {"pyproject.toml", "uv.lock", "Containerfile", "IMAGE_TAG", "CHANGELOG.md"},
    sorted(own_edits),
)
check("own tree: IMAGE_TAG", own_edits["IMAGE_TAG"] == f"{following}\n", own_edits["IMAGE_TAG"])
changed = [
    new
    for was, new in zip(
        own["Containerfile"].splitlines(), own_edits["Containerfile"].splitlines(), strict=True
    )
    if was != new
]
check(
    "own tree: the Containerfile's two LABELs and nothing else",
    changed
    == [f'LABEL version="{following}"', f'LABEL org.opencontainers.image.version="{following}"'],
    changed,
)

# What the next release ships, by section (a2432): the default version reads it.
PENDING_LOG = (
    "# Changelog\n\n## [Unreleased]\n\n### Removed\n- the --old flag; use --new\n\n"
    "## [6.32.0] - 2026-11-01\n\n### Added\n- old\n"
)
files = fragmented(PENDING_LOG)
check(
    "pending: Unreleased's entries, then each fragment's, the README not one",
    pending(files.get, files)
    == {
        "Removed": ["- the --old flag; use --new"],
        "Fixed": ["- the squash lands under Unreleased (a2400)"],
        "Added": ["- changelog fragments, so no two PRs share a line"],
    },
    pending(files.get, files),
)
check("pending: an empty Unreleased ships nothing", pending(fragmented().get, []) == {})
check("released: the newest released heading", released(PENDING_LOG) == "6.32.0")
check("released: none before a first release", released("## [Unreleased]\n") is None)

own_tree = {
    path: (ROOT / path).read_text()
    for path in ("pyproject.toml", "uv.lock", "Containerfile", "IMAGE_TAG", "CHANGELOG.md")
}
check(
    "own tree: its version strings agree",
    disagreements(own_tree.get, [], ["Containerfile"]) == [],
)

if __name__ == "__main__":
    sys.exit(finish())
