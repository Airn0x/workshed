"""The box's own code, as far as it runs without a box: which files it keeps, which it sweeps away."""
import contextlib
import hashlib
import importlib.util
import json
import os
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("box", Path(__file__).parent.parent / "workshed/box/box.py")
box = importlib.util.module_from_spec(spec)
spec.loader.exec_module(box)


@pytest.fixture
def copy(tmp_path, monkeypatch):
    """copy({path: body or ("link", target)}) brings the folder to exactly these files, and says which ones were asked for."""
    src = tmp_path / "src"
    src.mkdir()

    def copy(files, liar=None):
        asked = []

        def send(kind, data=b""):
            asked.extend(data)

        def frames():
            for p in asked if liar is None else liar:
                body = files.get(p, "")
                if isinstance(body, tuple):
                    yield "F", json.dumps({"path": p, "link": body[1]}).encode()
                else:
                    yield "F", json.dumps({"path": p}).encode()
                    yield "D", body.encode()
            yield "E", b""
        stream = frames()
        monkeypatch.setattr(box, "send", send)
        monkeypatch.setattr(box, "frame", lambda cap: next(stream))
        box.write_copy(src, {p: blob(b) for p, b in files.items()})
        return asked
    copy.src = src
    return copy



def blob(body):
    """What the list says of a file: git's name for its content, and its kind."""
    raw = (body[1] if isinstance(body, tuple) else body).encode()
    return [hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest(), "link" if isinstance(body, tuple) else "-", len(raw)]


def tree(src):
    return sorted(str(p.relative_to(src)) for p in src.rglob("*") if p.is_symlink() or not p.is_dir())


def test_the_copy_follows_the_project(copy):
    assert copy({"a": "1", "d/b": "2"}) == ["a", "d/b"]
    assert copy({"a": "1", "d/b": "3"}) == ["d/b"]
    assert copy({"a": "1", "d": "now a file"}) == ["d"] and tree(copy.src) == ["a", "d"]
    assert copy({"a/x": "now a folder", "l": ("link", "a/x")}) == ["a/x", "l"] and tree(copy.src) == ["a/x", "l"]
    assert (copy.src / "l").read_text() == "now a folder"


def test_what_a_job_left_behind_goes(copy):
    copy({"a": "1", "d/b": "2", "target/mine": "3"})
    for rel in ("junk/x", "d/new", "node_modules/m/i.js", "d/.venv/bin/p", "target/old"):
        (copy.src / rel).parent.mkdir(parents=True, exist_ok=True)
        (copy.src / rel).write_text("x")
    (copy.src / "a").write_text("changed by the job")
    other = copy.src.parent / "not mine"
    other.mkdir()
    (other / "x").write_text("x")
    os.symlink(other, copy.src / "etc")
    assert copy({"a": "1", "d/b": "2", "target/mine": "3"}) == ["a"] and (other / "x").exists()
    assert tree(copy.src) == ["a", "d/.venv/bin/p", "d/b", "node_modules/m/i.js", "target/mine"]


def test_a_change_a_job_hid_is_found(copy):
    """Same size, same date, another content; a program where a file was; a pipe, which would hold whoever opens it."""
    files = {"a": "1", "b": "2", "c": "3", "d": "4"}
    copy(files)
    was = (copy.src / "a").stat()
    (copy.src / "a").write_text("9")
    os.utime(copy.src / "a", ns=(was.st_atime_ns, was.st_mtime_ns))
    (copy.src / "b").chmod(0o755)
    (copy.src / "c").unlink()
    os.mkfifo(copy.src / "c")
    os.truncate(copy.src / "d", 1 << 40)                    # takes no room, but hours to read
    assert sorted(copy(files)) == ["a", "b", "c", "d"] and (copy.src / "a").read_text() == "1" and (copy.src / "c").read_text() == "3"


def test_only_caches_stay_in_the_home_folder(tmp_path):
    other, tmp_path = tmp_path / "not mine", tmp_path / "home"
    for folder in (other, tmp_path):
        folder.mkdir()
    (other / "x").write_text("x")
    for rel in (".cache/pip/x", ".npm/x", ".local/share/mise/installs/x", ".local/share/other/x", ".local/bin/node", ".bashrc", ".config/git/config", ".npmrc",
                ".cargo/config.toml", ".cargo/registry/x", ".gradle/init.d/x.gradle", "deep/" * 1200 + "x"):
        at = os.open(tmp_path, os.O_RDONLY)                 # step by step: the deep one is longer than a path may be
        for part in rel.split("/")[:-1]:
            with contextlib.suppress(FileExistsError):
                os.mkdir(part, dir_fd=at)
            at, old = os.open(part, os.O_RDONLY, dir_fd=at), at
            os.close(old)
        os.close(os.open(rel.split("/")[-1], os.O_CREAT | os.O_WRONLY, dir_fd=at))
        os.close(at)
    os.symlink(other, tmp_path / ".m2")
    (tmp_path / ".local").chmod(0)
    box.sweep_home(tmp_path)
    assert tree(tmp_path) == [".cache/pip/x", ".cargo/registry/x", ".local/share/mise/installs/x", ".npm/x"] and tree(other) == ["x"]


def test_a_full_disk(monkeypatch):
    """No room is no room, whether in bytes or in the number of files."""
    real = os.statvfs("/")

    def disk(**now):
        monkeypatch.setattr(box.os, "statvfs", lambda _: type("D", (), {k: now.get(k, getattr(real, k)) for k in dir(real) if k[:2] == "f_"}))
        return box.packed()
    assert not disk(f_bavail=10**9, f_frsize=4096, f_files=10**7, f_favail=10**6)
    assert disk(f_bavail=10, f_frsize=4096) and disk(f_bavail=10**9, f_frsize=4096, f_files=10**7, f_favail=100)


def test_a_folder_a_job_swapped_for_a_link(copy, tmp_path):
    copy({"d/b": "2"})
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "b").write_text("not yours")
    os.rename(copy.src / "d", copy.src / "e")
    os.symlink(outside, copy.src / "d")
    copy({"d/b": "3"})
    assert (outside / "b").read_text() == "not yours" and (copy.src / "d/b").read_text() == "3" and not (copy.src / "d").is_symlink()


@pytest.mark.parametrize("path", ["../x", "/x", "a/../../x", "a//b", "", "."])
def test_no_path_leaves_the_folder(copy, path):
    with pytest.raises(ValueError):
        copy({path: "1"})


def test_a_list_that_lies(copy):
    with pytest.raises(ValueError, match="not on the list"):
        copy({"a": "1"}, liar=["b"])
    with pytest.raises(ValueError, match="did not arrive"):
        copy({"a": "1"}, liar=[])
    assert copy({"a": "1"}) == ["a"]                # after a broken copy nothing counts as known


def test_results(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(box, "send", lambda kind, data=b"": sent.append((kind, data)))
    (tmp_path / "out/deep").mkdir(parents=True)
    (tmp_path / "out/deep/x").write_bytes(b"12")
    os.symlink("deep/x", tmp_path / "out/link")
    end = box.results(tmp_path, ["out", "out/deep/x", "none"], began=0)
    assert (end["got"], end["links"], end["old"], end["missed"]) == (1, 1, 0, 0)
    assert sent == [("F", {"path": "out/deep/x", "x": False}), ("D", b"12")]
    assert box.results(tmp_path, ["out"], began=9e9)["old"] == 1


def test_it_never_switches_your_computer_off():
    assert not box.SLEEPS.exists()
    with pytest.raises(SystemExit, match="never switches itself off"):
        box.idle()
