"""What a job sends back is the work of a program from outside: which files are taken, and where they land."""
import os

import pytest

from workshed import job
from workshed.job import Back, asked_for


@pytest.fixture
def back(tmp_path):
    made = []

    def back(*get, into="back"):
        made.append(Back(str(tmp_path / into), list(get)))
        return made[-1]
    yield back
    for b in made:
        b.drop()
    assert not list(tmp_path.glob(".workshed-*")), "the folder beside --into was left behind"


def fill(b, files: dict):
    for path, body in files.items():
        b.begins({"path": path, "x": path.endswith(".sh")})
        b.piece(body)


@pytest.mark.parametrize("path, pattern, fits", [
    ("dist/a/b.js", "dist", True), ("dist", "dist", True), ("distant/a", "dist", False), ("a/dist/b", "dist", False), ("r.txt", "*.txt", True),
    ("sub/r.txt", "*.txt", False), ("sub/deep/r.txt", "**/*.txt", True), ("r.txt", "**/*.txt", True), ("out/x/report.xml", "out/*/report.xml", True),
    ("out/report.xml", "out/*/report.xml", False), ("any/thing", ".", True)])
def test_what_was_asked_for(path, pattern, fits):
    wanted = [x for x in os.path.normpath(pattern).split("/") if x != "."]
    assert asked_for(path.split("/"), wanted) is fits


def test_all_of_it_arrives_at_once(back, tmp_path):
    b = back("out")
    fill(b, {"out/a.txt": b"1", "out/deep/run.sh": b"22"})
    assert not (tmp_path / "back").exists()                 # nothing half done is ever seen there
    assert b.take() is None
    assert (tmp_path / "back/out/a.txt").read_bytes() == b"1" and (tmp_path / "back/out/deep/run.sh").read_bytes() == b"22"
    assert os.access(tmp_path / "back/out/deep/run.sh", os.X_OK) and not os.access(tmp_path / "back/out/a.txt", os.X_OK)


@pytest.mark.parametrize("path, words", [
    ("out/../../x", "leave|not|path|Invalid"), ("/etc/x", "nobody asked"), ("other/x", "nobody asked"), ("", "nobody asked"), ("None", "nobody asked"),
    ("out/.git/hooks/pre-commit", "obey"), ("out/sub/CLAUDE.md", "obey"), ("out/.envrc", "obey"), ("out/HEAD", "obey"), ("out/x/head", "obey"),
    ("out/.vscode/tasks.json", "obey"), ("out/AGENT\u017f.md", "obey"), ("out/AGENTS\u200b.md", "obey"), ("out/.github/copilot-instructions.md", "obey"),
    ("out/.yarnrc.yml", "obey"), ("out/.hg/hgrc", "obey"), ("out/.github/workflows/x.yml", "obey"), ("out/" + "x" * 5000, "too many folders"), ("out/" + "d/" * 60 + "x", "too many folders"), ("out/.Git/config", "obey"), ("out/a.txt", "exists"),
    ("out/a.txt/below", "irectory")])
def test_one_bad_file_and_nothing_is_taken(back, tmp_path, path, words):
    import re
    b = back("out")
    fill(b, {"out/a.txt": b"fine"})
    fill(b, {path: b"evil"})
    fill(b, {"out/later.txt": b"fine too"})
    assert re.search(words, b.take() or "nothing said"), b.bad
    assert not (tmp_path / "back").exists() and not (tmp_path / "x").exists()


def test_too_much(back, monkeypatch):
    monkeypatch.setattr(job, "MAX_BACK", 10)
    b = back("out")
    fill(b, {"out/a": b"123456", "out/b": b"123456"})
    assert "came back" in b.take()
    monkeypatch.setattr(job, "MAX_BACK_FILES", 2)
    b = back("out")
    fill(b, {"out/a": b"", "out/b": b"", "out/c": b""})
    assert "over 2 files" in b.take()
    b = back("out")
    fill(b, {"out/1/2/3/4/a": b"", "out/b": b""})
    assert "too many folders" in b.take()


def test_a_folder_that_filled_up_meanwhile_stays_as_it_is(back, tmp_path):
    b = back("out")
    fill(b, {"out/a": b"new"})
    (tmp_path / "back").mkdir()
    (tmp_path / "back/mine").write_text("mine")
    assert b.take() and [p.name for p in (tmp_path / "back").iterdir()] == ["mine"]
