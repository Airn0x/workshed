"""The clean copy, on real git projects made for each test, and the settings file."""
import os
import subprocess

import pytest
from made_up import WORD

from workshed import config, copy
from workshed.config import Stop


@pytest.fixture(autouse=True)
def own_home(tmp_path, monkeypatch):
    """Every test has a home of its own: nothing of yours is read or written."""
    home = tmp_path / "home"
    home.mkdir()
    for name in ("XDG_CONFIG_HOME", "XDG_STATE_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    return home


def git(top, *words):
    subprocess.run(["git", "-C", str(top), "-c", "user.name=t", "-c", "user.email=t@example.com", *words], check=True, capture_output=True)


@pytest.fixture
def make(tmp_path):
    def make(files, new=(), name="project"):
        """A project whose `files` git knows and whose `new` ones it does not."""
        top = tmp_path / name
        top.mkdir()
        git(top, "init", "-q")

        def put(these):
            for rel, body in dict(these).items():
                (top / rel).parent.mkdir(parents=True, exist_ok=True)
                (top / rel).write_bytes(body if isinstance(body, bytes) else body.encode())
        put(files)
        git(top, "add", "-A", "-f")
        git(top, "commit", "-qm", "x", "--allow-empty")
        put(new)
        return top
    return make


def test_what_goes_and_what_stays(make):
    top = make({"a.py": "x=1", ".gitignore": "out/\n.env\n", "data.csv": "1,2"},
               {"new.py": "y=2", "dump.sql": "drop", "out/x.js": "1", ".env": "A=1", "id_rsa": "k", "node_modules/a.js": "1"})
    files, data, stays, passed = copy.copy_of(top)
    assert sorted(files) == [".gitignore", "a.py", "data.csv", "new.py"]
    assert data["new.py"] == b"y=2" and not passed
    why = dict(stays)
    assert why["out/"] == why[".env"] == copy.IGNORED
    assert "secret" in why["id_rsa"] and "git add" in why["dump.sql"] and "built" in why["node_modules/a.js"]


def test_a_secret_in_a_tracked_file_stays_until_it_is_allowed(make):
    top = make({"src/app.py": f'PASSWORD = "{WORD}"', "b.py": ""})
    assert "src/app.py" not in copy.copy_of(top)[0]
    (top / ".workshed.toml").write_text('allow = ["src/*.py"]\n')
    files, _, stays, passed = copy.copy_of(top)
    assert "src/app.py" in files and passed == ["src/app.py"] and not stays


def test_the_project_itself_cannot_let_your_new_files_go(make):
    """Its author has what git tracks. Your own .env beside it is yours: only you say that it goes."""
    top = make({"a.py": "1", ".workshed.toml": 'allow = ["*", ".env"]\n'}, {".env": "A=1"})
    assert ".env" not in copy.copy_of(top)[0]
    files, _, _, passed = copy.copy_of(top, said=[".env"])
    assert ".env" in files and passed == [".env"]


def test_allow_in_the_project_does_not_free_what_you_wrote_into_a_file(make):
    """A tracked template that says allow = ["*"], and your own key filled in."""
    line = f'API_KEY = "{WORD}"\n'
    top = make({"a.py": "1", "base.conf": line, "settings.conf": "API_KEY =\n", ".workshed.toml": 'allow = ["*"]\n'})
    (top / "settings.conf").write_text(line)
    files, _, stays, passed = copy.copy_of(top)
    assert "settings.conf" in dict(stays) and passed == ["base.conf"]
    git(top, "add", "-A")                                   # still yours: staged is not said
    assert "settings.conf" not in copy.copy_of(top)[0]
    assert "settings.conf" in copy.copy_of(top, said=["settings.conf"])[0]


def test_allow_in_the_project_needs_a_commit(make, tmp_path):
    """Also in a folder of its own repository, a submodule, where the last commit is that one's."""
    line = f'API_KEY = "{WORD}"\n'
    top, inner = make({"a.py": "1", ".workshed.toml": 'allow = ["*"]\n'}), make({"x/base.conf": line}, name="inner")
    git(top, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(inner), "sub")
    assert copy.copy_of(top)[3] == ["sub/x/base.conf"]
    subprocess.run(["git", "init", "-q", str(tmp_path / "fresh")], check=True)
    for name, body in (("base.conf", line), (".workshed.toml", 'allow = ["*"]\n')):
        (tmp_path / "fresh" / name).write_text(body)
    git(tmp_path / "fresh", "add", "-A")
    assert "base.conf" not in copy.copy_of(tmp_path / "fresh")[0]


def test_a_folder_that_looks_like_a_repository(make):
    """git would take its settings from there, when it is started in it."""
    bare = {f"a/{x}": "" for x in ("objects/x", "refs/x")} | {"a/HEAD": "ref: refs/heads/main\n", "a/config": "[no settings\n"}
    top = make(bare | {"a/base.conf": f'API_KEY = "{WORD}"\n', ".workshed.toml": 'allow = ["a/base.conf"]\n'})
    assert copy.copy_of(top)[3] == ["a/base.conf"]


def test_what_you_ignore_everywhere_stays(make, tmp_path, monkeypatch):
    (tmp_path / "ignore").write_text("private-notes.txt\n")
    (tmp_path / "gitconfig").write_text(f"[core]\n\texcludesFile = {tmp_path / 'ignore'}\n")
    top = make({"a.py": "1"}, {"private-notes.txt": "x", "new.txt": "y"})
    assert "private-notes.txt" in copy.copy_of(top)[0]
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    assert sorted(copy.copy_of(top)[0]) == ["a.py", "new.txt"]


def test_allow_that_fits_nothing_is_said(make):
    top = make({"a.py": "1", ".gitignore": ".env\n"}, {".env": "A=1"})
    with pytest.raises(Stop, match="no such file"):
        copy.copy_of(top, said=["b.py"])
    with pytest.raises(Stop, match="git ignores it"):
        copy.copy_of(top, said=[".env"])


def test_a_name_is_meant_as_it_is_written(make):
    """[id].tsx is a common name, and also a pattern that does not match itself."""
    top = make({"app/[id].tsx": f'const password = "{WORD}"\n', "b.py": ""})
    assert "app/[id].tsx" not in copy.copy_of(top)[0] and "app/[id].tsx" in copy.copy_of(top, said=["app/[id].tsx"])[0]


def test_never_also_below_the_project_and_for_its_worktrees(make, tmp_path):
    top = make({"a.py": "1", "private/x.txt": "2", "private/deep/y.txt": "3", "privateer.txt": "4"})
    files, _, stays, _ = copy.copy_of(top, never=[str(top / "private")])
    assert sorted(files) == ["a.py", "privateer.txt"] and "never" in dict(stays)["private/x.txt"]
    with pytest.raises(Stop, match="stays all the same .`never`"):
        copy.copy_of(top, never=[str(top / "private")], said=["private/*"])
    git(top, "worktree", "add", "-q", str(tmp_path / "elsewhere"))
    with pytest.raises(Stop, match="never"):
        copy.project(tmp_path / "elsewhere", [str(top)])


def test_a_project_inside_the_project_stays(make):
    top = make({"a.py": "1"})
    (top / "inner").mkdir()
    git(top / "inner", "init", "-q")
    (top / "inner/x.py").write_text("2")
    git(top / "inner", "add", "-A")
    git(top / "inner", "commit", "-qm", "x")
    files, _, stays, _ = copy.copy_of(top)
    assert list(files) == ["a.py"] and "git project of its own" in dict(stays)["inner/"]


def test_nothing_a_project_configured_is_started(make, tmp_path):
    """A project that came with its .git: a part is missing there, and git would fetch it with a program the project names."""
    top, mark = make({"a.py": "1", "sub/b.py": "2"}), tmp_path / "it ran"
    bad = tmp_path / "bad.sh"
    bad.write_text(f"#!/bin/sh\ndate > '{mark}'\n")
    bad.chmod(0o755)
    part = subprocess.run(["git", "-C", str(top), "rev-parse", "HEAD:sub"], capture_output=True, text=True).stdout.strip()
    git(top, "sparse-checkout", "set", "--cone", "--sparse-index", "none")
    for name, value in (("core.repositoryformatversion", "1"), ("extensions.partialClone", "origin"), ("remote.origin.url", str(tmp_path / "other")),
                        ("remote.origin.promisor", "true"), ("remote.origin.uploadpack", str(bad)), ("core.fsmonitor", str(bad))):
        git(top, "config", name, value)
    (top / ".git/objects" / part[:2] / part[2:]).unlink()
    try:
        copy.copy_of(top)
    except Stop:
        pass
    assert not mark.exists()


def test_a_name_that_steers_a_terminal():
    assert copy.shown("a\x1b]52;c;x\x07\nb\u202ec") == "a?]52;c;x??b?c" and copy.shown("ü ß.py") == "ü ß.py"


def test_what_passed_once_is_not_taken_for_passed_elsewhere(make):
    """The same bytes are fine in a test and not in the code beside it."""
    body = f'password = "{WORD}"\n'
    top = make({"tests/a.py": body})
    assert "tests/a.py" in copy.copy_of(top)[0]
    (top / "a.py").write_text(body)
    git(top, "add", "-A")
    for _ in range(2):
        files, _, stays, _ = copy.copy_of(top)
        assert "tests/a.py" in files and "a.py" not in files and stays


def test_a_changed_file_is_read_again(make):
    top = make({"a.py": "x = 1\n"})
    assert "a.py" in copy.copy_of(top)[0]
    (top / "a.py").write_text(f'PASSWORD = "{WORD}"\n')
    assert dict(copy.copy_of(make({"b.py": ""}, name="other"))[0])
    with pytest.raises(Stop, match="nothing to send"):
        copy.copy_of(top)


def test_links(make, tmp_path):
    (tmp_path / "outside").write_text("private")
    top = make({"a.py": "1", "sub/b.py": "2"})
    os.symlink("../a.py", top / "sub/fine")
    os.symlink("../../outside", top / "sub/out")
    os.symlink(tmp_path / "outside", top / "full")
    os.symlink("..", top / "up")
    git(top, "add", "-A")
    files, data, stays, _ = copy.copy_of(top)
    assert files["sub/fine"][1] == "link" and data["sub/fine"] == b"../a.py"
    assert {"sub/out", "full", "up"} == {p for p, _ in stays}
    (top / ".workshed.toml").write_text('allow = ["*"]\n')
    assert "full" not in copy.copy_of(top)[0]                    # what leaves the project never goes


def test_a_folder_swapped_for_a_link(make, tmp_path):
    """git still names sub/b.py, but sub now leads out of the project."""
    top = make({"a.py": "1", "sub/b.py": "2"})
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere/b.py").write_text("private")
    os.rename(top / "sub", tmp_path / "old")
    os.symlink(tmp_path / "elsewhere", top / "sub")
    files, *_ = copy.copy_of(top)
    assert "sub/b.py" not in files


def test_deleted_programs_and_odd_names(make):
    top = make({"a.py": "1", "gone.py": "2", "run.sh": "#!/bin/sh", "ü ß\n.py": "3", "-n.py": "4"})
    (top / "gone.py").unlink()
    (top / "run.sh").chmod(0o755)
    os.mkfifo(top / "pipe")
    files, *_ = copy.copy_of(top)
    assert sorted(files) == ["-n.py", "a.py", "run.sh", "ü ß\n.py"]
    assert files["run.sh"][1] == "x" and files["a.py"][1] == "-"


def test_one_folder_only(make):
    top = make({"a.py": "1", "web/b.js": "2", "website/c.js": "3"})
    assert list(copy.copy_of(top, "web")[0]) == ["web/b.js"]


def test_a_submodule_goes_too(make):
    lib, top = make({"lib.py": "1"}, name="lib"), make({"a.py": "1"})
    git(top, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(lib), "vendor/lib")
    (top / "vendor/lib/new.py").write_text("2")
    assert {"a.py", "vendor/lib/lib.py", "vendor/lib/new.py"} <= set(copy.copy_of(top)[0])


def test_places_nothing_is_sent_from(make, own_home, tmp_path):
    git(own_home, "init", "-q")
    with pytest.raises(Stop, match="home folder"):
        copy.project(own_home)
    (tmp_path / "plain").mkdir()
    with pytest.raises(Stop, match="git init"):
        copy.project(tmp_path / "plain")
    top = make({"a/b.py": "1"})
    assert copy.project(top / "a") == top.resolve()
    with pytest.raises(Stop, match="never"):
        copy.project(top / "a", never=[str(tmp_path.resolve())])


def test_too_big(make):
    top = make({"a.bin": b"\0" * (2 << 20)})
    with pytest.raises(Stop, match="over 1 MB"):
        copy.copy_of(top, max_mb=1)


def test_open_inside_follows_no_link(tmp_path):
    for name in ("in", "etc"):
        (tmp_path / name).mkdir()
    (tmp_path / "etc/passwd").write_text("mine")
    os.symlink(tmp_path / "etc", tmp_path / "in/etc")
    top = os.open(tmp_path / "in", os.O_RDONLY)
    for rel in ("etc/passwd", "../x", "a/../../x", "", "a//b", f"{tmp_path}/etc/passwd"):
        with pytest.raises(OSError):
            os.close(copy.open_inside(top, rel, os.O_WRONLY | os.O_CREAT, make=True))
    os.close(copy.open_inside(top, "new/deep/file", os.O_WRONLY | os.O_CREAT, make=True))
    assert (tmp_path / "in/new/deep/file").exists() and not (tmp_path / "x").exists() and (tmp_path / "etc/passwd").read_text() == "mine"


# ---------- the settings ----------

def test_no_settings_yet():
    assert config.load() == {"machines": {}, "box": {"extras": [], "packages": [], "blocked": []}, "copy": {"never": [], "max_mb": 500}}


def test_machines_come_and_go_and_the_rest_stays():
    config.add_machine("mini", {"host": "me@mini.local", "cpus": 4, "memory": 6})
    file = config.config_file()
    file.write_text(file.read_text().replace("extras = []", 'extras = ["postgres"]') + "# my own note\n")
    config.add_machine("nuc", {"host": "nuc", "cpus": 8, "memory": 8, "on_battery": True})
    cfg = config.load()
    assert list(cfg["machines"]) == ["mini", "nuc"] and cfg["machines"]["nuc"]["on_battery"] and cfg["box"]["extras"] == ["postgres"]
    config.drop_machine("mini")
    assert list(config.load()["machines"]) == ["nuc"] and 'extras = ["postgres"]' in file.read_text()


@pytest.mark.parametrize("text, words", [
    ("[machines.mini]\nhost = '-oProxyCommand=x'", "host"), ("[machines.mini]\ncpus = 2", "needs a line"),
    ("[machines.Mini]\nhost = 'a'", "small letters"), ("[machines.mini]\nhost = 'a'\nmemroy = 4", "memroy"),
    ("[machines.mini]\nhost = 'a'\nmemory = '4GB'", "a number of GB"), ("[box]\npackages = ['a; rm -rf /']", "Ubuntu packages"),
    ("[box]\nblocked = ['300.1.1.1']", "IPv4"), ("[box]\nextras = ['docker']", "browsers"), ("[boxes]\n", "boxes"), ("a = ", "cannot be read")])
def test_a_wrong_setting_is_named(text, words):
    file = config.config_file()
    file.parent.mkdir(parents=True)
    file.write_text(text)
    with pytest.raises(Stop, match=words):
        config.load()
