"""The breadcrumb guard, watched failing.

A guard nobody has seen fail is a guard nobody should trust. These build
throwaway repositories on disk and check that each rule fires when it should
and stays quiet when it should not.

The rule they exist for: the FIRST version of the guard computed its own root
by counting parent directories. In a repo laid out differently it resolved
above the repo, found no documents, and passed — reporting success for a
project it had never looked at.
"""
import importlib.util
import pathlib

import pytest

# Loaded BY PATH, not by name. A plain `import test_doc_breadcrumbs` relies on
# pytest having put this directory on sys.path, which it does for a plain
# folder and does not when `tests/` is a package — so the meta-test errored in
# exactly the repos whose layout differed. The same class of fragility the
# guard itself was hardened against.
_spec = importlib.util.spec_from_file_location(
    "doc_breadcrumbs_guard",
    pathlib.Path(__file__).with_name("test_doc_breadcrumbs.py"))
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


def make_repo(tmp_path: pathlib.Path, index: str, docs: dict[str, str],
              nested: str = "tests") -> pathlib.Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / "CLAUDE.md").write_text(index)
    if docs:
        (root / "docs").mkdir()
        for name, body in docs.items():
            (root / "docs" / name).write_text(body)
    (root / nested).mkdir(parents=True, exist_ok=True)
    return root


def test_it_finds_the_root_whatever_the_layout(tmp_path):
    # The bug that motivated this: `parents[2]` is right for Tools/tests and
    # wrong for tests, and wrong meant PASSING.
    root = make_repo(tmp_path, "x", {}, nested="Tools/tests")
    deep = root / "Tools/tests/test_x.py"
    deep.write_text("")
    assert guard.find_root(deep) == root

    shallow = root / "tests/test_x.py"
    shallow.parent.mkdir(parents=True, exist_ok=True)
    shallow.write_text("")
    assert guard.find_root(shallow) == root


def test_it_refuses_to_guess_when_there_is_no_repo(tmp_path):
    stray = tmp_path / "loose" / "test_x.py"
    stray.parent.mkdir(parents=True)
    stray.write_text("")
    with pytest.raises(AssertionError, match="no .git above"):
        guard.find_root(stray)


def test_an_unreferenced_document_is_caught(tmp_path):
    root = make_repo(tmp_path, "| docs/seen.md | open when doing the thing |",
                     {"seen.md": "", "unseen.md": ""})
    assert guard.unreferenced(root) == ["unseen.md"]


def test_a_fully_indexed_project_is_quiet(tmp_path):
    root = make_repo(
        tmp_path,
        "| docs/a.md | open when doing the thing |\n"
        "| docs/b.md | open when doing the other thing |",
        {"a.md": "", "b.md": ""})
    assert guard.unreferenced(root) == []
    assert guard.dangling(root) == []
    assert guard.unrouted(root) == []


def test_a_promise_to_a_deleted_document_is_caught(tmp_path):
    root = make_repo(tmp_path,
                     "| docs/gone.md | open when doing the thing |", {})
    assert guard.dangling(root) == ["gone.md"]


def test_an_archived_document_may_still_be_referenced(tmp_path):
    root = make_repo(tmp_path,
                     "| docs/old.md | superseded |", {})
    (root / "docs" / "archive").mkdir(parents=True)
    (root / "docs" / "archive" / "old.md").write_text("")
    assert guard.dangling(root) == []


def test_a_bare_filename_does_not_count_as_routing(tmp_path):
    root = make_repo(tmp_path, "- docs/plan.md", {"plan.md": ""})
    assert guard.unrouted(root) == ["plan.md: - docs/plan.md"]


def test_a_line_that_says_when_counts(tmp_path):
    root = make_repo(tmp_path,
                     "| docs/plan.md | open before proposing any slice |",
                     {"plan.md": ""})
    assert guard.unrouted(root) == []
