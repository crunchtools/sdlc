#!/usr/bin/env python3
"""`sdlc_jobs/life/test.py` must map a diff to the tests it touches, and never to none.

Each case builds a tiny repo in a temp directory and asks `plan` what to run, or `sibling`
what to start; nothing here runs podman or git.

Run: tests/test_life_test.py   (needs python3 only)
"""

from __future__ import annotations

import contextlib
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sdlc_jobs._core import CannotRunError
from sdlc_jobs.life import test as life_test

PYPROJECT = '[project]\nname = "demo"\n'
CONTAINERFILE = "FROM scratch\nCOPY src/ /app/src/\n"
REPO = "crunchtools/demo"


@contextlib.contextmanager
def repo(files: dict[str, str]) -> Iterator[Path]:
    """A fake checkout holding `files`."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for rel, text in files.items():
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(text)
        yield root


def refusal(fn: Callable[[], Any]) -> str:
    """The message of the CannotRunError `fn` raises, or a failed assertion."""
    try:
        fn()
    except CannotRunError as exc:
        return str(exc)
    raise AssertionError("expected a refusal (exit 2)")


def src_tree(**extra: str) -> dict[str, str]:
    return {
        "pyproject.toml": PYPROJECT,
        "src/pkg/__init__.py": "",
        "src/pkg/mod.py": "X = 1\n",
        "src/pkg/other.py": "Y = 1\n",
        "tests/test_mod.py": "def test_x(): pass\n",
        "tests/test_cli.py": "import pkg.mod\n",
        "tests/test_from.py": "from pkg.mod import X\n",
        "tests/test_pkgfrom.py": "from pkg import mod\n",
        "tests/test_unrelated.py": "import os\n",
        **extra,
    }


def planned(files: dict[str, str], changed: list[str], want_image: bool | None = None) -> Any:
    with repo(files) as root:
        return life_test.plan(root, changed, want_image, REPO)


def test_a_changed_test_file_runs_itself() -> None:
    p = planned(src_tree(), ["tests/test_unrelated.py"])
    assert p.pytest == "files" and p.tests == ["tests/test_unrelated.py"], p


def test_a_source_module_runs_its_test_and_every_importer() -> None:
    p = planned(src_tree(), ["src/pkg/mod.py"])
    assert p.pytest == "files", p
    assert sorted(p.tests) == [
        "tests/test_cli.py",
        "tests/test_from.py",
        "tests/test_mod.py",
        "tests/test_pkgfrom.py",
    ], p.tests
    assert "tests/test_unrelated.py" not in p.tests


def test_a_flat_layout_module_maps_the_same_way() -> None:
    files = {
        "pyproject.toml": PYPROJECT,
        "pkg/__init__.py": "",
        "pkg/mod.py": "",
        "tests/test_mod.py": "",
        "tests/test_cli.py": "import pkg.mod\n",
        "tests/test_unrelated.py": "import os\n",
    }
    p = planned(files, ["pkg/mod.py"])
    assert p.pytest == "files" and sorted(p.tests) == ["tests/test_cli.py", "tests/test_mod.py"], p


def test_a_package_init_maps_to_tests_importing_the_package() -> None:
    files = src_tree(**{"tests/test_pkg.py": "import pkg\n"})
    p = planned(files, ["src/pkg/__init__.py"])
    assert p.pytest == "files", p
    assert "tests/test_pkg.py" in p.tests and "tests/test_cli.py" in p.tests, p.tests
    assert "tests/test_from.py" in p.tests  # pkg.anything
    assert "tests/test_unrelated.py" not in p.tests


def test_a_helper_beside_the_tests_runs_the_tests_that_import_it() -> None:
    files = {
        "pyproject.toml": PYPROJECT,
        "tests/helper.py": "X = 1\n",
        "tests/test_a.py": "import helper\n",
        "tests/test_b.py": "import os\n",
    }
    p = planned(files, ["tests/helper.py"])
    assert p.pytest == "files" and p.tests == ["tests/test_a.py"], p


def test_the_map_adds_the_tests_a_glob_names() -> None:
    files = src_tree(
        **{
            "pyproject.toml": PYPROJECT
            + '[tool.sdlc.test.map]\n"static/**" = ["tests/test_ui.py"]\n',
            "tests/test_ui.py": "",
            "static/app.css": "",
        }
    )
    p = planned(files, ["static/app.css"])
    assert p.pytest == "files" and p.tests == ["tests/test_ui.py"], p


def test_a_map_naming_a_missing_test_cannot_run() -> None:
    files = src_tree(
        **{
            "pyproject.toml": PYPROJECT
            + '[tool.sdlc.test.map]\n"static/**" = ["tests/test_nope.py"]\n'
        }
    )
    msg = refusal(lambda: planned(files, ["static/app.css"]))
    assert "tests/test_nope.py" in msg, msg


def test_a_map_with_an_empty_list_cannot_run() -> None:
    files = src_tree(**{"pyproject.toml": PYPROJECT + '[tool.sdlc.test.map]\n"static/**" = []\n'})
    assert "at least one test" in refusal(lambda: planned(files, ["static/app.css"]))


def test_an_unknown_test_key_cannot_run() -> None:
    files = src_tree(**{"pyproject.toml": PYPROJECT + "[tool.sdlc.test]\nbogus = 1\n"})
    assert "bogus" in refusal(lambda: planned(files, ["src/pkg/mod.py"]))


def test_a_suite_file_runs_the_whole_suite_and_says_why() -> None:
    files = src_tree(**{"tests/conftest.py": "", "uv.lock": ""})
    for path in ("tests/conftest.py", "pyproject.toml", "uv.lock"):
        p = planned(files, [path])
        assert p.pytest == "all" and not p.tests, (path, p)
        assert any(path in w for w in p.why), (path, p.why)


def test_a_module_no_test_names_runs_the_suite() -> None:
    p = planned(src_tree(), ["src/pkg/other.py"])
    assert p.pytest == "all", p
    assert any("no test that names it" in w for w in p.why), p.why


def test_an_empty_diff_runs_the_suite() -> None:
    p = planned(src_tree(), [])
    assert p.pytest == "all", p
    assert any("diff is empty" in w for w in p.why), p.why


def test_a_deleted_test_file_alone_runs_the_suite() -> None:
    p = planned(src_tree(), ["tests/test_gone.py"])
    assert p.pytest == "all", p


def test_a_file_the_map_cannot_place_runs_the_suite() -> None:
    files = src_tree(**{"README.md": "hi\n"})
    p = planned(files, ["README.md"])
    assert p.pytest == "all", p
    assert any("README.md" in w for w in p.why), p.why


def image_tree() -> dict[str, str]:
    return src_tree(Containerfile=CONTAINERFILE)


def test_a_copied_source_reaches_the_image_and_still_runs_its_tests() -> None:
    p = planned(image_tree(), ["src/pkg/mod.py"])
    assert p.image is True and p.pytest == "files", p
    assert "tests/test_mod.py" in p.tests, p


def test_a_copy_of_the_whole_context_places_any_file() -> None:
    files = src_tree(Containerfile="FROM x\nCOPY . /app/\n", **{"static/app.css": ""})
    p = planned(files, ["static/app.css"])
    assert p.image is True and p.pytest == "files" and p.tests == [], p


def test_a_containerfile_change_alone_is_the_boots_to_test() -> None:
    p = planned(image_tree(), ["Containerfile"])
    assert p.image is True and p.pytest == "files" and p.tests == [], p


def test_no_image_makes_a_containerfile_change_run_the_suite() -> None:
    p = planned(image_tree(), ["Containerfile"], want_image=False)
    assert p.image is False and p.pytest == "all", p


def test_image_without_a_containerfile_cannot_run() -> None:
    msg = refusal(lambda: planned(src_tree(), ["src/pkg/mod.py"], want_image=True))
    assert "builds no image" in msg, msg


def test_a_copy_from_another_stage_is_not_a_source() -> None:
    text = "FROM x AS builder\nCOPY --from=builder /x /y\nCOPY src/ /app/\nADD a.txt b.txt /dst/\n"
    assert life_test.copy_sources(text) == ["src/", "a.txt", "b.txt"]
    assert life_test.copy_sources("COPY --from=builder /x /y\n") == []
    p = planned(src_tree(Containerfile="FROM x\nCOPY --from=builder /x /y\n"), ["src/pkg/mod.py"])
    assert p.image is False, p


def test_no_pyproject_means_no_pytest() -> None:
    files = {"tests/test_a.py": "", "src/pkg/mod.py": ""}
    p = planned(files, ["src/pkg/mod.py"])
    assert p.pytest == "none" and not p.tests, p


def test_a_project_subdirectory_maps_relative_to_it() -> None:
    files = {
        "pyproject.toml": PYPROJECT + '[tool.sdlc]\nproject = "sub"\n',
        "sub/pyproject.toml": PYPROJECT,
        "sub/src/pkg/mod.py": "",
        "sub/tests/test_mod.py": "",
        "sub/tests/test_cli.py": "import pkg.mod\n",
    }
    p = planned(files, ["sub/src/pkg/mod.py"])
    assert p.pytest == "files" and sorted(p.tests) == ["tests/test_cli.py", "tests/test_mod.py"], p
    p = planned(files, ["sub/tests/test_cli.py"])
    assert p.tests == ["tests/test_cli.py"], p


def test_changed_paths_refuses_a_quoted_or_dotted_line() -> None:
    assert "not a plain path" in refusal(lambda: life_test.changed_paths('"a\\tb.py"\n'))
    assert "not a plain path" in refusal(lambda: life_test.changed_paths("a/../b.py\n"))


def test_changed_paths_collapses_duplicates_in_order() -> None:
    assert life_test.changed_paths("b.py\na.py\n\nb.py\n") == ["b.py", "a.py"]


def test_records_are_tab_separated_lines() -> None:
    p = life_test.Plan(pytest="files", tests=["tests/test_a.py", "tests/test_b.py"], image=True)
    assert p.records() == [
        "pytest\tfiles",
        "test\ttests/test_a.py",
        "test\ttests/test_b.py",
        "image\tyes",
    ]
    assert life_test.Plan(pytest="all").records() == ["pytest\tall", "image\tno"]


def test_records_refuse_a_test_path_that_looks_like_an_option() -> None:
    p = life_test.Plan(tests=["-x"])
    assert "cannot be passed on safely" in refusal(p.records)


def test_sibling_mounts_the_repo_and_socket_and_runs_the_shell() -> None:
    host = life_test.Host(repo="/h/repo", socket="/h/sock", tmp="/h/tmp", image="localhost/me:1")
    argv = life_test.sibling("n1", "localhost/demo:test", "echo hi", host, ["--security-opt=x"])
    assert argv[:2] == ["podman", "run"] and "--security-opt=x" in argv
    assert argv[argv.index("--name") + 1] == "n1"
    mounts = [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]
    assert "/h/repo:/h/repo" in mounts and "/h/sock:/var/run/docker.sock" in mounts, mounts
    assert argv[argv.index("-w") + 1] == "/h/repo"
    assert "IMAGE=localhost/demo:test" in argv
    assert argv[argv.index("--entrypoint") + 1] == "bash"
    tail = argv[argv.index("localhost/me:1") :]
    assert tail == ["localhost/me:1", "-euo", "pipefail", "-c", "echo hi"], tail


def main() -> int:
    tests = {n: f for n, f in globals().items() if n.startswith("test_") and callable(f)}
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
    import sys

    sys.exit(main())
