"""`sdlc test`: the tests a diff touches, then its image's boot, in seconds.

Advice for the inner loop, never a gate: `sdlc push` stays the verdict before a
push and CI stays the authority (docs/lifecycle.md). bin/sdlc's `test` case runs
this module twice, as `sdlc life test map` and `sdlc life test boot`, and does
the rest on the host: the diff (git sees the clone, this container sees a
mount), `sdlc pytest -- <files>` between the two, and the podman socket `boot`
builds through, which lives only as long as the command.

`map` reads the changed paths on stdin, one per line and repo-relative, and
writes the plan on stdout, one record per line, its fields split by a tab:

    pytest  all | files | none   the whole suite, the `test` lines, or no pytest
    test    <path>               a test file, relative to the Python project
    image   yes | no             whether `boot` runs

Why each choice was made goes to stderr, for the person reading. The rules, in
order, for every changed path:

    a test file (test_*.py, *_test.py) runs itself;
    `[tool.sdlc.test] map` globs add the tests they name;
    conftest.py, pyproject.toml, a lockfile or the test config runs the suite;
    a Python module runs tests/test_<name>.py and every test file whose imports
    name it, found by parsing the test tree (`ast`, nothing imported);
    a Python module no test names runs the suite, and says so;
    anything else the image is built from is the boot's to test;
    anything left over runs the suite.

A change never maps to no tests. "Ran nothing, passed" is the lie this tooling
exists to prevent, so a plan with no test and no boot is the whole suite.

`boot` builds each image the repo publishes as `localhost/<name>:test` and runs
its `[tool.sdlc.image]` boot-command and contract-test against it, as the `boot`
job runs them against the pushed digest (sdlc_jobs/boot.py): repo shell, run by
bash in a container of this image beside the one under test, with the repo at
its host path, TMPDIR beside it, the socket and the host's network.
"""

from __future__ import annotations

import argparse
import ast
import glob
import json
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from sdlc_jobs._boot import TIMEOUT, boot_settings
from sdlc_jobs._core import (
    CLEAN,
    FOUND,
    PODMAN_CANNOT_CREATE,
    Image,
    build_args,
    cannot,
    image_settings,
    images,
    no_new_privileges,
    pr_build_paths,
    step,
    tool_sdlc,
)
from sdlc_jobs.boot import SOCKET_PATH, work
from sdlc_jobs.check import IMAGE_INPUTS

ME = "sdlc test"
ORG = "crunchtools"
# What changes how every test runs, wherever it sits.
SUITE_FILES = re.compile(
    r"(^|/)(conftest\.py|pyproject\.toml|setup\.py|setup\.cfg|pytest\.ini|tox\.ini|sdlc\.toml"
    r"|uv\.lock|poetry\.lock|pdm\.lock|Pipfile|Pipfile\.lock)$|(^|/)requirements[^/]*\.txt$"
)
TEST_FILE = re.compile(r"(test_[^/]*|[^/]*_test)\.py")
DEFAULT_TEST_ROOTS = ("tests", "test")
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".tox", "build", "dist"}
# A field this module hands bin/sdlc's shell: no separator, no option.
PLAIN = re.compile(r"[^\x00-\x1f\x7f]+")
TEST_KEYS = {"map"}
COPY_LINE = re.compile(r"\s*(?:COPY|ADD)\s+(.*)", re.IGNORECASE)


def say(msg: str) -> None:
    print(f"{ME}: {msg}", file=sys.stderr, flush=True)


# ------------------------------------------------------------------------ map


@dataclass
class Plan:
    pytest: str = "files"  # all | files | none
    tests: list[str] = field(default_factory=list)
    image: bool = False
    why: list[str] = field(default_factory=list)  # each line said, in order

    def records(self) -> list[str]:
        out = [f"pytest\t{self.pytest}"]
        out += [f"test\t{plain(t)}" for t in self.tests]
        out.append(f"image\t{'yes' if self.image else 'no'}")
        return out


def plain(path: str) -> str:
    """A path bin/sdlc can carry in one field and pytest reads as a file; or a 2."""
    if not PLAIN.fullmatch(path) or path.startswith("-"):
        cannot(f"the test path {path!r} cannot be passed on safely")
    return path


def changed_paths(text: str) -> list[str]:
    """The repo-relative paths git listed, deduplicated in order; a quoted one is a 2."""
    out: dict[str, None] = {}
    for line in text.splitlines():
        if not line:
            continue
        # git quotes a name with a control character, a quote or a backslash even
        # with core.quotePath off; such a name cannot be placed honestly.
        if line.startswith(('"', "/")) or ".." in line.split("/"):
            cannot(f"git listed {line!r}, which is not a plain path in the repo")
        out[line] = None
    return list(out)


def project_of(root: Path) -> str:
    """`[tool.sdlc] project`, the Python project's directory, as `sdlc pytest` reads it."""
    raw = tool_sdlc(root).get("project", ".")
    if not isinstance(raw, str) or raw.startswith("/") or ".." in raw.split("/"):
        cannot(f"[tool.sdlc] project must be a relative path inside the repo; got {raw!r}")
    return raw.strip("/") or "."


def test_settings(root: Path) -> dict[re.Pattern[str], list[str]]:
    """`[tool.sdlc.test] map`: repo-path globs -> the test files they run; or a 2."""
    given = tool_sdlc(root).get("test", {})
    if not isinstance(given, dict):
        cannot("[tool.sdlc.test] must be a table")
    if stray := sorted(set(given) - TEST_KEYS):
        cannot(f"[tool.sdlc.test] has {', '.join(stray)}; its only key is `map`")
    raw = given.get("map", {})
    if not isinstance(raw, dict):
        cannot('[tool.sdlc.test] map must be a table of "glob" = ["tests/test_x.py"]')
    out: dict[re.Pattern[str], list[str]] = {}
    for g, tests in raw.items():
        where = f"[tool.sdlc.test] map {g!r}"
        if not g.strip() or g.startswith("/") or "\\" in g or ".." in g.split("/"):
            cannot(f"{where} is not a glob of paths inside the repo")
        if not isinstance(tests, list) or not tests or not all(isinstance(t, str) for t in tests):
            # An empty list would map a change to no tests, which nothing may do.
            cannot(f"{where} must name at least one test file")
        pattern = glob.translate(g, recursive=True, include_hidden=True, seps="/")
        out[re.compile(pattern)] = tests
    return out


def pytest_config(project: Path) -> dict:
    path = project / "pyproject.toml"
    try:
        text = path.read_text()
    except OSError as exc:
        cannot(f"{path} does not read: {exc}")
    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        cannot(f"{path} does not parse: {exc}")
    found = doc.get("tool", {}).get("pytest", {}).get("ini_options", {})
    return found if isinstance(found, dict) else {}


def test_roots(project: Path) -> list[str]:
    """Where the tests are, relative to the project: pytest's testpaths, or tests/ or test/."""
    given = pytest_config(project).get("testpaths")
    if isinstance(given, list) and all(isinstance(g, str) for g in given) and given:
        roots = [g.strip("/") for g in given]
    else:
        roots = [r for r in DEFAULT_TEST_ROOTS if (project / r).is_dir()] or ["."]
    return [r for r in roots if r and ".." not in r.split("/") and not r.startswith("/")]


def py_files(project: Path, roots: Sequence[str]) -> list[str]:
    """Every .py under the test roots, project-relative, sorted; vendored trees skipped."""
    out: set[str] = set()
    for r in roots:
        top = project / r
        if top.is_file() and top.suffix == ".py":
            out.add(r)
            continue
        for dirpath, dirnames, filenames in os.walk(top):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for f in filenames:
                if f.endswith(".py"):
                    out.add(str(PurePosixPath(Path(dirpath, f).relative_to(project))))
    return sorted(out)


def imports_of(source: str) -> set[str]:
    """The modules a file's absolute imports name: `from a import b` names a and a.b."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            out.add(node.module)
            out.update(f"{node.module}.{alias.name}" for alias in node.names)
    return out


def module_names(rel: str, roots: Sequence[str]) -> list[str]:
    """The dotted names a project-relative .py file is imported by.

    From the project root, from under src/, and from the test root it sits in,
    which is how a test imports a helper beside it. `pkg/__init__.py` is `pkg`.
    """
    parts = list(PurePosixPath(rel).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    bases = [()] + [tuple(PurePosixPath(r).parts) for r in ("src", *roots) if r != "."]
    out: list[str] = []
    for base in bases:
        if tuple(parts[: len(base)]) == base and len(parts) > len(base):
            name = ".".join(parts[len(base) :])
            if name not in out:
                out.append(name)
    return out


def in_roots(rel: str, roots: Sequence[str]) -> bool:
    return any(r in (".", rel) or rel.startswith(r + "/") for r in roots)


def is_test(rel: str, roots: Sequence[str]) -> bool:
    return bool(TEST_FILE.fullmatch(PurePosixPath(rel).name)) and in_roots(rel, roots)


@dataclass
class TestTree:
    """The test files of a project, and an index of what they import, read once."""

    project: Path
    roots: list[str]
    tests: list[str]
    # module -> the tests importing it or anything under it: `import a.b.c` is
    # filed under a, a.b and a.b.c, so a lookup is one step for any module.
    importers: dict[str, list[str]]
    named: dict[str, list[str]]  # file name -> the tests with it, for test_<module>.py

    @classmethod
    def read(cls, project: Path) -> TestTree:
        roots = test_roots(project)
        tests = [f for f in py_files(project, roots) if is_test(f, roots)]
        importers: dict[str, list[str]] = {}
        for t in tests:
            names = imports_of((project / t).read_text(errors="replace"))
            prefixes = {
                ".".join(n.split(".")[:k]) for n in names for k in range(1, n.count(".") + 2)
            }
            for prefix in prefixes:
                importers.setdefault(prefix, []).append(t)
        named: dict[str, list[str]] = {}
        for t in tests:
            named.setdefault(PurePosixPath(t).name, []).append(t)
        return cls(project, roots, tests, importers, named)

    def naming(self, rel: str) -> list[str]:
        """Tests for one module: tests/test_<name>.py, then each test that imports it."""
        names = module_names(rel, self.roots)
        if not names:
            return []
        stem = names[0].rpartition(".")[2]
        own = (f"test_{stem}.py", f"{stem}_test.py")
        hits = dict.fromkeys(t for f in own for t in self.named.get(f, ()))
        for n in names:
            hits.update(dict.fromkeys(self.importers.get(n, ())))
        return [t for t in hits if t != rel]


def copy_sources(text: str) -> list[str]:
    """The context paths a Containerfile's COPY and ADD take, `--from` stages left out."""
    joined = re.sub(r"\\\r?\n", " ", text)
    out: list[str] = []
    for line in joined.splitlines():
        found = COPY_LINE.match(line)
        if found is None:
            continue
        rest = found.group(1).strip()
        args: list[str]
        if rest.startswith("["):
            try:
                loaded = json.loads(rest)
            except ValueError:
                continue
            args = [str(a) for a in loaded] if isinstance(loaded, list) else []
        else:
            args = rest.split()
        flags = [a for a in args if a.startswith("--")]
        if any(f.startswith("--from") for f in flags):
            continue
        srcs = [a for a in args if not a.startswith("--")][:-1]
        out += [s for s in srcs if "://" not in s]
    return out


def source_pattern(context: str, src: str) -> re.Pattern[str]:
    """A repo-path regex for one COPY source: itself, and everything under it."""
    src = src.removeprefix("./").rstrip("/")
    base = "" if context in ("", ".") else context.strip("/") + "/"
    whole = base + src if src not in ("", ".") else base.rstrip("/")
    if not whole:
        return re.compile(r".*")
    body = glob.translate(whole, recursive=True, include_hidden=True, seps="/")
    # The end anchor is \Z before Python 3.14 and \z from it.
    return re.compile(re.sub(r"\\[Zz]$", "", body) + r"(?:/.*)?\Z")


def image_inputs(root: Path, repo: str) -> list[re.Pattern[str]] | None:
    """What each image `repo` publishes is built from, as repo-path regexes; None for none."""
    own = images(root, repo)
    if not own:
        return None
    out = [IMAGE_INPUTS, *pr_build_paths(image_settings(root, repo))]
    for img in own:
        cf, ctx = img.containerfile or root_containerfile(root), img.context or "."
        try:
            text = (root / cf).read_text(errors="replace")
        except OSError as exc:
            cannot(f"{cf} does not read: {exc}")
        out += [source_pattern(ctx, s) for s in copy_sources(text)]
    return out


def root_containerfile(root: Path) -> str:
    """The root image's file: Containerfile, or Dockerfile in a repo that has only that."""
    return next(
        (f for f in ("Containerfile", "Dockerfile") if (root / f).is_file()), "Containerfile"
    )


def repo_of(env: Mapping[str, str]) -> str:
    """`crunchtools/<name>`, the name the checkout's directory has, as bin/sdlc's
    SDLC_PROJECT gives it."""
    name = env.get("SDLC_PROJECT", "")
    if not name:
        cannot("SDLC_PROJECT is not set: run this through bin/sdlc")
    return f"{ORG}/{name}"


@dataclass
class Mapper:
    """One diff's placing: what each path adds to the tests, or why it runs the suite."""

    project_dir: str
    tree: TestTree | None  # None: the repo has no Python tests
    mapping: dict[re.Pattern[str], list[str]]
    booted: set[str]  # the changed paths the image's boot tests, when it runs
    chosen: dict[str, None] = field(default_factory=dict)  # the tests, in the order found
    suite: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def picked(self) -> list[str]:
        return list(self.chosen)

    def add(self, found: Iterable[str]) -> None:
        self.chosen.update(dict.fromkeys(found))

    def kind(self, path: str, rel: str | None) -> str:
        """suite, test, module or other: which rule places `path`."""
        if SUITE_FILES.search(path):
            return "suite"
        if self.tree is None or rel is None:
            return "other"
        if is_test(rel, self.tree.roots):
            return "test"
        return "module" if rel.endswith(".py") else "other"

    def place(self, path: str) -> None:
        placed = False
        for pattern, tests in self.mapping.items():
            if pattern.match(path):
                self.add(tests)
                placed = True
        rel, tree = rel_to(path, self.project_dir), self.tree
        match self.kind(path, rel):
            case "suite":
                self.suite.append(f"{path} changes how every test runs")
            case "test" if tree is not None and rel is not None:
                if (tree.project / rel).is_file():
                    self.add([rel])
                elif not placed:
                    self.notes.append(f"{path} was deleted, so it has nothing to run")
            case "module" if tree is not None and rel is not None:
                hits = tree.naming(rel)
                self.add(hits)
                if not hits and not placed:
                    self.suite.append(f"{path} has no test that names it")
            case _:
                if not placed and path not in self.booted:
                    self.suite.append(f"{path} is nothing the map can place")


def plan(root: Path, changed: Sequence[str], want_image: bool | None, repo: str) -> Plan:
    """The plan for `changed`, every rule above applied; `want_image` is --image/--no-image."""
    result = Plan()
    inputs = image_inputs(root, repo)
    if want_image and inputs is None:
        cannot("--image, but this repo builds no image")
    in_image = [p for p in changed if inputs and any(r.match(p) for r in inputs)]
    result.image = inputs is not None and (
        want_image is True or (want_image is None and bool(in_image))
    )
    proj_dir = project_of(root)
    project = root / proj_dir
    tree = TestTree.read(project) if (project / "pyproject.toml").is_file() else None
    mapper = Mapper(
        proj_dir,
        tree if tree is not None and tree.tests else None,
        test_settings(root),
        set(in_image) if result.image else set(),
    )
    for path in changed:
        mapper.place(path)
    result.why += mapper.notes
    decide(result, mapper, project, not changed)
    if result.image:
        result.why.append(
            "the image: " + ("--image" if want_image else f"{in_image[0]} is built into it")
        )
    return result


def decide(result: Plan, mapper: Mapper, project: Path, empty: bool) -> None:
    """The pytest half of `result`: none, the whole suite, or the files picked."""
    if mapper.tree is None:
        result.pytest = "none"
        result.why.append("this repo has no Python tests to run")
        return
    for t in mapper.picked:
        if not (project / t).is_file():
            cannot(f"[tool.sdlc.test] map names {t}, which is not a file in the project")
    if mapper.suite:
        result.pytest = "all"
        result.why += [f"the whole suite: {w}" for w in mapper.suite]
    elif mapper.picked:
        result.tests = mapper.picked
        result.why += [f"runs {t}" for t in mapper.picked]
    elif result.image:
        result.why.append("no test maps to this change; the image's boot is its test")
    else:
        result.pytest = "all"
        why = "the diff is empty" if empty else "the diff names no test"
        result.why.append(f"the whole suite: {why}, and a change never maps to no tests")


def rel_to(path: str, project: str) -> str | None:
    """`path`, relative to the Python project; None when it lies outside it."""
    if project == ".":
        return path
    return path[len(project) + 1 :] if path.startswith(project + "/") else None


# ----------------------------------------------------------------------- boot


@dataclass
class Host:
    """What bin/sdlc hands `boot`: host paths the engine resolves, and this image."""

    repo: str  # the repo on the host, mounted at its own path into the shell's container
    socket: str  # the podman socket bin/sdlc started, on the host
    tmp: str  # TMPDIR and HOME for the shell, on the host
    image: str  # this image, which runs the shell: bash and the podman shim

    @classmethod
    def of(cls, env: Mapping[str, str]) -> Host:
        keys = ("SDLC_HOST_REPO", "SDLC_TEST_SOCKET", "SDLC_TEST_TMP", "SDLC_TEST_IMAGE")
        if missing := [k for k in keys if not env.get(k)]:
            cannot(f"{', '.join(missing)} not set: `sdlc test` runs this through bin/sdlc")
        return cls(
            repo=env["SDLC_HOST_REPO"],
            socket=env["SDLC_TEST_SOCKET"],
            tmp=env["SDLC_TEST_TMP"],
            image=env["SDLC_TEST_IMAGE"],
        )


def boot(root: Path, env: Mapping[str, str]) -> int:
    """Build each image as localhost/<name>:test, then run its boot shell; 0, 1 or a 2."""
    host = Host.of(env)
    own = images(root, repo_of(env))
    if not own:
        cannot("this repo builds no image")
    nnp = no_new_privileges(env, ask)
    for img in own:
        tag = build(root, img)
        if run_shells(img, tag, host, nnp, env) == FOUND:
            return FOUND
    return CLEAN


def ask(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, check=False)


def build(root: Path, img: Image) -> str:
    """`podman build` of one image through the socket; its tag, or a 2."""
    if img.settings.get("rhsm"):
        cannot(f"{img.name} builds with RHSM secrets, which a local build does not hold")
    tag = f"localhost/{img.name}:test"
    argv = ["podman", "build", "--format", str(img.settings.get("format") or "docker")]
    for kv in build_args(img.settings):
        argv += ["--build-arg", kv]
    argv += ["-f", img.containerfile or root_containerfile(root), "-t", tag, img.context or "."]
    step(f"build {tag}")
    rc = subprocess.run(argv, cwd=root, check=False).returncode
    if rc != 0:
        cannot(f"podman build of {img.name} exited {rc}")
    return tag


def run_shells(img: Image, tag: str, host: Host, nnp: list[str], env: Mapping[str, str]) -> int:
    """boot-command, then contract-test, as the `boot` job runs them; 1 on the first failure."""
    shells = work(img.settings)
    if not shells:
        print(f"{img.name}: no boot-command or contract-test; the build is its test", flush=True)
        return CLEAN
    spec = boot_settings(img.settings)
    timeout = spec.timeout if spec is not None else TIMEOUT
    for n, (what, shell) in enumerate(shells):
        step(f"{img.name}: {what}")
        name = f"sdlc-test-{os.getpid()}-{img.name}-{n}"
        try:
            rc = subprocess.run(
                sibling(name, tag, shell, host, nnp), env=dict(env), check=False, timeout=timeout
            ).returncode
        except subprocess.TimeoutExpired:
            print(f"{what}: FAILED: still running after {timeout}s", flush=True)
            return FOUND
        finally:
            subprocess.run(["podman", "rm", "--force", name], capture_output=True, check=False)
        if rc == PODMAN_CANNOT_CREATE:
            cannot(f"{what}: podman could not start the container (exit 125); nothing was judged")
        if rc != 0:
            print(f"{what}: FAILED: exited {rc}", flush=True)
            return FOUND
        print(f"{what}: passed", flush=True)
    return CLEAN


def sibling(name: str, tag: str, shell: str, host: Host, nnp: Sequence[str]) -> list[str]:
    """`podman run` of `shell` beside the engine's containers, as boot.sibling builds it."""
    given = {
        "CI": "true",
        "HOME": host.tmp,
        "TMPDIR": host.tmp,
        "GITHUB_WORKSPACE": host.repo,
        "CONTAINER_HOST": f"unix://{SOCKET_PATH}",
        "DOCKER_HOST": f"unix://{SOCKET_PATH}",
        "IMAGE": tag,
    }
    return [
        *["podman", "run", "--rm", "--name", name, "--network=host", *nnp],
        "--security-opt=label=disable",
        *["-v", f"{host.repo}:{host.repo}", "-v", f"{host.tmp}:{host.tmp}"],
        *["-v", f"{host.socket}:{SOCKET_PATH}", "-w", host.repo],
        *[w for k, v in sorted(given.items()) for w in ("-e", f"{k}={v}")],
        *["--entrypoint", "bash", host.image, "-euo", "pipefail", "-c", shell],
    ]


# ----------------------------------------------------------------------- main


def arguments() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="sdlc life test")
    sub = ap.add_subparsers(dest="what", required=True)
    m = sub.add_parser("map", help="changed paths on stdin -> the plan on stdout")
    which = m.add_mutually_exclusive_group()
    which.add_argument("--image", dest="image", action="store_const", const=True)
    which.add_argument("--no-image", dest="image", action="store_const", const=False)
    sub.add_parser("boot", help="build each image and run its boot shell")
    return ap


def main(argv: Sequence[str]) -> int:
    """`map` or `boot`, in the repo bin/sdlc mounted as the working directory."""
    args = arguments().parse_args(list(argv))
    if args.what == "boot":
        return boot(Path.cwd(), os.environ)
    result = plan(Path.cwd(), changed_paths(sys.stdin.read()), args.image, repo_of(os.environ))
    for line in result.why:
        say(line)
    print("\n".join(result.records()), flush=True)
    return CLEAN
