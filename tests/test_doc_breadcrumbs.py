"""Every document is reachable from the file that is always read.

DROP THIS INTO ANY PROJECT. It needs no configuration and no knowledge of where
it sits in the tree.

Why it exists: notes fail in one specific way, repeatedly — the note is good,
and nothing leads to it. Only a few things are guaranteed to be read at the
start of a session (the CLAUDE.md files, MEMORY.md, comments in files being
edited, and a failing test). Everything else is invisible until something sends
you there. A plan, an RFC or a decision ledger that nothing links to will be
rediscovered, contradicted, or quietly re-litigated.

The first time it ran on a real repo it found thirteen of sixteen documents
unreferenced — including the main plan, and a decisions ledger written
specifically to stop settled decisions being re-opened.

It is checked by `test_doc_breadcrumbs_meta.py`, which builds throwaway repos
and proves each rule FAILS when it should. A guard nobody has watched fail is
a guard nobody should trust — and the first version of this file computed its
own root by counting parent directories, which silently found nothing in a
repo laid out differently and passed.
"""
import pathlib
import re

import pytest

#: The file guaranteed to be read.
INDEX = "CLAUDE.md"
#: Where documents live, and what inside it is superseded rather than live.
DOCS = "docs"
ARCHIVE = "archive"
#: An entry must carry this much beyond the filename to count as routing.
MIN_ROUTING_CHARS = 15


def find_root(start: pathlib.Path | None = None) -> pathlib.Path:
    """The repository root, by walking up to the `.git` that owns this file.

    NOT by counting parents. The first version used `parents[2]`, which is
    correct for `<root>/Tools/tests/` and wrong for `<root>/tests/` — where it
    resolves ABOVE the repo, finds no documents, and passes. A guard that
    cannot find the thing it guards must not report success.
    """
    here = (start or pathlib.Path(__file__)).resolve()
    for parent in here.parents:
        if (parent / ".git").exists():
            return parent
    raise AssertionError(
        f"no .git above {here} — this guard cannot tell which project it is in")


def live_docs(root: pathlib.Path) -> list[pathlib.Path]:
    docs = root / DOCS
    return sorted(docs.glob("*.md")) if docs.is_dir() else []


# MARK: - The rules, as functions, so the meta-test can drive them

def unreferenced(root: pathlib.Path) -> list[str]:
    """Documents the index never mentions."""
    text = (root / INDEX).read_text()
    return [p.name for p in live_docs(root) if p.name not in text]


def dangling(root: pathlib.Path) -> list[str]:
    """Documents the index promises that do not exist."""
    text = (root / INDEX).read_text()
    named = {n for n in re.findall(rf"{DOCS}/([A-Za-z0-9._-]+\.md)", text)
             if "*" not in n}
    return sorted(n for n in named
                  if not (root / DOCS / n).exists()
                  and not (root / DOCS / ARCHIVE / n).exists())


def unrouted(root: pathlib.Path) -> list[str]:
    """Listed, but with nothing saying WHEN to open it.

    "Open when touching the payment schema" routes. "notes on payments" does
    not. Deliberately crude: the failure it catches is an index written as an
    afterthought, and that looks like a bare list of filenames.
    """
    text = (root / INDEX).read_text()
    bare = []
    for path in live_docs(root):
        for line in text.splitlines():
            if path.name not in line:
                continue
            remainder = line.replace(path.name, "").strip(" |`-*[]()#:")
            if len(remainder) < MIN_ROUTING_CHARS:
                bare.append(f"{path.name}: {line.strip()}")
            break
    return bare


# MARK: - The tests this project runs

@pytest.fixture(scope="module")
def root() -> pathlib.Path:
    found = find_root()
    if not (found / DOCS).is_dir():
        pytest.skip(f"{found.name} has no {DOCS}/ — nothing to keep reachable")
    assert (found / INDEX).exists(), (
        f"{found.name} has {DOCS}/ but no {INDEX}: there is no file guaranteed "
        "to be read, so nothing can point at those documents")
    return found


def test_every_document_is_reachable_from_the_index(root):
    """A document nothing points at does not exist."""
    missing = unreferenced(root)
    assert not missing, (
        f"these documents exist and {INDEX} does not mention them, so nothing "
        "will send a session to them:\n  " + "\n  ".join(missing))


def test_the_index_does_not_promise_documents_that_are_gone(root):
    """A trail to something deleted is worse than no trail."""
    gone = dangling(root)
    assert not gone, (
        f"{INDEX} points at documents that do not exist:\n  " + "\n  ".join(gone))


def test_the_index_says_when_to_open_each_document(root):
    """A list of filenames does not route anyone."""
    bare = unrouted(root)
    assert not bare, (
        "these are listed but not ROUTED — say when to open them:\n  "
        + "\n  ".join(bare))
