"""Whole jobs through the program as it is typed, against a stand-in for ssh (stand_in.py) that runs the box's real code."""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from made_up import WORD

HERE = Path(__file__).resolve().parent
GOOD_MAC = "Darwin\narm64\n8\n17179869184\n200\n2.3.2\n1\n0\nnone\nours\n\tinet 127.0.0.1 netmask 0xff000000\n\tinet 203.0.113.9 netmask 0xffffff00\nseen inet 198.51.100.7"


@pytest.fixture
def world(tmp_path):
    class World:
        top, home, folder = tmp_path / "project", tmp_path / "home", tmp_path / "world"

        def __init__(self):
            for d in (self.top, self.home, self.folder, tmp_path / "bin"):
                d.mkdir()
            ssh = tmp_path / "bin/ssh"
            ssh.write_text(f"#!/bin/sh\nexec {sys.executable} {HERE / 'stand_in.py'} \"$@\"\n")
            ssh.chmod(0o755)
            self.env = {"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "HOME": str(self.home), "WORLD": str(self.folder),
                        "PYTHONPATH": str(HERE.parent), "GIT_CONFIG_GLOBAL": "/dev/null", "LANG": "C.UTF-8"}
            subprocess.run(["git", "init", "-q", str(self.top)], check=True)
            self.put("a.txt", "one\n")

        def put(self, rel, body):
            path = self.top / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body)

        def machine(self, name, mem=3000, cpus=4, **plan):
            """A machine that is set up; plan: what happens, kind by kind."""
            self.plan(name, **plan)
            settings, learned = self.home / ".config/workshed", self.home / ".local/state/workshed/machines"
            settings.mkdir(parents=True, exist_ok=True)
            learned.mkdir(parents=True, exist_ok=True)
            with open(settings / "config.toml", "a") as f:
                f.write(f'[machines.{name}]\nhost = "me@{name}"\ncpus = {cpus}\nmemory = 4\n')
            (learned / f"{name}.json").write_text(json.dumps(
                {"mem": mem, "cpus": cpus, "all": [mem + 1000, cpus * 1.25], "own": [], "made": {"cpus": cpus, "memory": 4}}))

        def plan(self, name, **plan):
            (self.folder / f"{name}.json").write_text(json.dumps({k: v if isinstance(v, list) else [v] for k, v in plan.items()}))

        def start(self, *words, cwd=None):
            return subprocess.Popen([sys.executable, "-m", "workshed", *words], cwd=cwd or self.top, env=self.env, text=True,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def do(self, *words, cwd=None, code=0):
            p = self.start(*words, cwd=cwd)
            out, err = p.communicate(timeout=50)
            assert p.returncode == code, (p.returncode, out, err)
            return out, err

        def run(self, *words, code=0, opts=(), cwd=None):
            return self.do("run", *opts, "--", *words, code=code, cwd=cwd)

        def log(self):
            file = self.folder / "log"
            return file.read_text().splitlines() if file.exists() else []

        def heads(self):
            return [json.loads(line) for line in (self.folder / "heads").read_text().splitlines()]
    return World()


# ---------- a job ----------

def test_output_exit_code_and_folder(world):
    world.machine("a")
    world.put("sub/b.txt", "two\n")
    out, err = world.run("sh", "-c", "cat b.txt ../a.txt; echo oops >&2; exit 7", code=7, cwd=world.top / "sub")
    assert out == "two\none\n" and "oops\n" in err and "ended with 7" in err


def test_only_what_changed_is_sent_and_old_files_go(world):
    world.machine("a")
    world.put("b.txt", "b")
    assert "2 of 2 files sent" in world.run("sh", "-c", "mkdir node_modules junk; echo kept > node_modules/x; echo > junk/y")[1]
    world.put("b.txt", "c")
    out, err = world.run("sh", "-c", "cat b.txt node_modules/x; ls")
    assert "1 of 2 files sent" in err and out.split() == ["ckept", "a.txt", "b.txt", "node_modules"]
    (world.top / "b.txt").unlink()
    assert world.run("ls")[0].split() == ["a.txt", "node_modules"]


def test_files_come_back(world):
    world.machine("a")
    out, err = world.run("sh", "-c", "mkdir -p out/deep; echo 1 > out/x; echo 2 > out/deep/y; chmod +x out/x; ln -s x out/link; echo 3 > z",
                         opts=["--get", "out", "--into", "back"])
    assert "2 files are in back" in err and "1 links stayed" in err
    assert sorted(str(p.relative_to(world.top / "back")) for p in (world.top / "back").rglob("*") if p.is_file()) == ["out/deep/y", "out/x"]
    assert os.access(world.top / "back/out/x", os.X_OK) and not list(world.top.glob(".workshed-*"))
    assert "not a new or empty folder" in world.run("true", opts=["--get", "out", "--into", "back"], code=125)[1]
    assert "nothing matched --get nope" in world.run("true", opts=["--get", "nope"], code=125)[1]
    assert "ended with 7" in world.run("sh", "-c", "exit 7", opts=["--get", "nope"], code=7)[1]


def test_files_come_back_without_into(world):
    world.machine("a")
    world.run("sh", "-c", "echo 1 > r.txt", opts=["--get", "*.txt"])
    found = [p.name for p in (world.top / "workshed-out").rglob("*.txt")]
    assert sorted(found) == ["a.txt", "r.txt"]
    assert not subprocess.run(["git", "-C", world.top, "status", "--short", "workshed-out"], capture_output=True).stdout
    ignore = world.top / "workshed-out/.gitignore"
    assert ignore.read_text() == "*\n"
    ignore.write_text("!r.txt\n")
    world.run("true", opts=["--get", "a.txt"])
    assert ignore.read_text() == "!r.txt\n"                 # yours, once it is there


@pytest.mark.parametrize("path, word", [("out/../../x", "path"), ("other/x", "nobody asked"), ("out/CLAUDE.md", "obey"), ("out/.git/config", "obey"),
                                        ("/etc/x", "nobody asked"), ("out/fine.txt", "exists")])
def test_an_answer_the_job_made_up(world, path, word):
    world.machine("a", run=f"evil {path}")
    _, err = world.run("true", opts=["--get", "out", "--into", "back"], code=125)
    assert "no file was taken" in err and word in err.lower() and not (world.top / "back").exists() and not (world.top.parent / "x").exists()


def test_nonsense_is_no_red_test(world):
    world.machine("a", run="evil nonsense")
    assert "made no sense" in world.run("true", code=125)[1]


def test_what_stays_is_said(world):
    world.machine("a")
    world.put("app.py", f'PASSWORD = "{WORD}"')
    _, err = world.run("false", code=1)
    assert "1 files stay here: app.py" in err and "--allow app.py" in err
    assert "1 files go although" in world.run("cat", "app.py", opts=["--allow", "app.py"])[1]
    out, err = world.do("run", "--dry")
    assert "a.txt" in out.splitlines() and "# stays: app.py: a password" in out and "nothing ran" in err


def test_no_key_in_the_command(world):
    world.machine("a")
    assert "keys stay here" in world.run("true", opts=["--env", f"DB_PASSWORD={WORD}"], code=125)[1]
    assert world.run("sh", "-c", "echo $DB_PASSWORD $CI $DO_NOT_TRACK", opts=["--env", "DB_PASSWORD=made-up-1"])[0].split()[0] == "made-up-1"
    assert not any("run" in line for line in world.log()[1:])


# ---------- machines that are full, away or gone ----------

def test_no_machine_is_no_red_test(world):
    assert "workshed add" in world.run("true", code=75)[1]
    world.machine("a", run="never")
    assert "made for others" in world.run("true", code=125)[1]


def test_a_full_one_is_asked_again(world):
    world.machine("a", run=["full", "full", "ok"])
    assert world.run("echo", "hi")[0] == "hi\n" and world.log() == ["a run full", "a run full", "a run ok"]


def test_no_room_in_time(world):
    world.machine("a", run="full")
    assert "nothing ran: a: no room" in world.run("true", opts=["--wait", "2"], code=75)[1]


def test_a_sleeping_box_is_woken(world):
    world.machine("a", run=["away", "ok"], state=["Stopped\n60%"])
    assert "waking the box on a" in world.run("true")[1] and world.log() == ["a run away", "a state Stopped\n60%".split("\n")[0], "60%", "a start ok", "a run ok"]


@pytest.mark.parametrize("state, word", [("Stopped\n5%", "needs its memory"), ("Stopped\n60%\nbattery", "battery"), ("none\n60%", "no box on it"),
                                         ("away", "cannot be reached")])
def test_a_machine_left_alone_and_another_one_does_it(world, state, word):
    world.machine("a", run="away", state=state)
    assert word in world.run("true", opts=["--wait", "1"], code=75)[1]
    world.machine("b")
    assert world.run("echo", "hi")[0] == "hi\n"
    assert not any("a start" in line for line in world.log())


def test_a_broken_box_with_jobs_of_others_is_not_forced(world):
    """Broken can mean that only Lima's own helper died and the box goes on working."""
    world.machine("a", run="away", state="Broken\n60%", jobs="3")
    assert "does not answer" in world.run("true", opts=["--wait", "1"], code=75)[1]
    assert "a jobs 3" in world.log() and not any("start" in line for line in world.log())
    world.plan("a", run=["away", "ok"], state="Broken\n60%", jobs="0")
    world.do("on", "a")
    world.run("true")
    assert "a restart ok" in world.log()


def test_a_lost_job_starts_again_but_not_with_once(world):
    world.machine("a", run=["lost", "ok"])
    out, err = world.run("echo", "hi")
    assert out == "hi\n" and "went away while the job ran" in err
    world.plan("a", run=["lost", "ok"])
    assert "went away" in world.run("true", opts=["--once"], code=76)[1]
    world.plan("a", run="lost")
    assert "3 times" in world.run("true", code=76)[1]


def test_too_little_memory_by_our_guess(world):
    world.machine("a", run=["memory", "ok"])
    assert "runs again with more" in world.run("true")[1] and [h["mem"] for h in world.heads()] == [1500, 3000]
    world.plan("a", run="memory")
    assert "out of memory (it had 700 MB)" in world.run("true", opts=["--mem", "700"], code=137)[1]


def test_memory_is_learned(world):
    world.machine("a")
    for _ in range(2):
        world.run("true")
    assert [h["mem"] for h in world.heads()] == [1500, 725]           # the stand-in says: a third of what it had


def test_over_its_time(world):
    world.machine("a", run="time")
    assert "its limit" in world.run("true", opts=["--max", "5"], code=124)[1]


# ---------- ending ----------

def until(what, seconds=20):
    end = time.monotonic() + seconds
    while not what():
        assert time.monotonic() < end, "it did not happen"
        time.sleep(0.05)


def test_ctrl_c_and_cancel_end_everything(world):
    """What the job started is ended by the jail, which is not here: tests/real.sh sees to that. So the loop ends itself."""
    world.machine("a")
    for n, end in enumerate((lambda p: p.send_signal(signal.SIGINT), lambda p: world.do("cancel", "all"))):
        mark, over = world.folder / f"alive-{n}", world.folder / f"over-{n}"
        p = world.start("run", "--", "sh", "-c", f"for i in $(seq 600); do [ -e {over} ] && exit; date > {mark}; sleep 0.1; done")
        try:
            until(mark.exists)
            assert "1 running" in world.do("ps")[0] and json.loads(world.do("ps", "--json")[0])[0]["state"] == "running"
            end(p)
            assert p.wait(20) == 130 and "0 running" in world.do("ps")[0]
        finally:
            over.touch()


def test_nobody_reads(world):
    world.machine("a")
    p = subprocess.run(f"{sys.executable} -m workshed run -- yes | head -1", shell=True, cwd=world.top, env=world.env, capture_output=True,
                       text=True, timeout=40)
    assert p.stdout == "y\n" and "nobody reads" in p.stderr


def test_shared_room(world):
    """Two big jobs do not fit together: the second starts when the first has ended."""
    world.machine("a", mem=1500)
    mark, go = world.folder / "first", world.folder / "go"
    one = world.start("run", "--mem", "1500", "--", "sh", "-c", f"date > {mark}; until [ -e {go} ]; do sleep 0.1; done")
    until(mark.exists)
    two = world.start("run", "--mem", "1500", "--", "true")
    until(lambda: "no room, 1 running" in world.do("ps")[0])            # it says why it waits after 3 seconds
    go.touch()
    assert "waits (a: no room, 1 running)" in two.communicate(timeout=40)[1]
    assert one.wait(20) == two.returncode == 0


# ---------- the machines ----------

def test_add_shows_a_plan_and_asks(world):
    world.plan("mac", facts=GOOD_MAC)
    out, err = world.do("add", "mini", "me@mac", code=1)
    assert "4 cores and 6 GB" in out and "nothing was changed" in err and not (world.folder / "created").exists()
    world.plan("mini")                                      # its box, by the name it has here
    out, err = world.do("add", "mini", "me@mac", "--yes", "--memory", "5")
    made = (world.folder / "created").read_text()
    assert "--memory=5" in made and "--cpus=4" in made and "mini is ready" in err
    assert 'host = "me@mac"' in (world.home / ".config/workshed/config.toml").read_text()
    import tarfile
    with tarfile.open(world.folder / "setup.tar") as tar:
        shut = tar.extractfile("shut").read().decode().split()
        assert "203.0.113.0/24" in shut and "198.51.100.7/32" in shut            # its own network, and the address the internet sees
        assert tar.extractfile("door.pub").read().startswith(b"ssh-ed25519 ")
    assert (world.home / ".local/state/workshed/key").stat().st_mode & 0o77 == 0
    assert "2 GB" not in world.do("machines")[0] and "careful: the address" not in err
    world.plan("mini", facts=GOOD_MAC.replace("none\nours", "Running 60022 4 5368709120\nours").replace("\nseen inet 198.51.100.7", ""))
    world.plan("mac", facts=GOOD_MAC.replace("none\nours", "Running 60022 4 5368709120\nours").replace("\nseen inet 198.51.100.7", ""))
    assert "careful: the address" in world.do("update", "mini")[1]


@pytest.mark.parametrize("facts, words", [
    ("denied", "ssh-copy-id"), (GOOD_MAC.replace("\n2.3.2\n", "\n-\n"), "brew install lima"), (GOOD_MAC.replace("2.3.2", "1.2.1"), "too old"),
    (GOOD_MAC.replace("Darwin", "Linux").replace("\n1\n0\n", "\n0\n1\n"), "no /dev/kvm"), (GOOD_MAC.replace("Darwin", "Linux"), "apt install qemu"),
    (GOOD_MAC.replace("Darwin", "Linux").replace("\n1\n0\n", "\nclosed\n1\n"), "usermod"), (GOOD_MAC.replace("\n200\n", "\n9\n"), "9 GB free"),
    ("Linux\nriscv64\n4\n8589934592\n50\n2.3.2\n1\n1\nnone\nours", "not supported"),
    (GOOD_MAC.replace("\n1\n0\nnone", "\nold\n0\nnone"), "macOS is too old"),
    (GOOD_MAC.replace("none\nours", "Running 60022 4 6442450944\nforeign"), "did not make"), ("welcome to my router", "no Mac or Linux")])
def test_a_machine_that_cannot_join_says_what_is_missing(world, facts, words):
    world.plan("pc", facts=facts)
    assert words in world.do("add", "pc", "me@pc", "--yes", code=1)[1]
    assert not (world.home / ".config/workshed/config.toml").exists()


def test_add_asks_for_sizes_that_make_sense(world):
    world.plan("mac", facts=GOOD_MAC)
    for words, said in ((["--port", "222"], "--port should be"), (["--memory", "1"], "--memory should be"), (["--disk", "3"], "--disk should be")):
        assert said in world.do("add", "mini", "me@mac", "--yes", *words, code=125)[1]
    assert not world.log()                                  # said before the machine was asked anything
    world.machine("a")
    assert "is known already" in world.do("add", "a", "--memory", "5", code=125)[1]


def test_joining_a_box_another_computer_made(world):
    """It is taken as it is: its port and its size are what the machine says, not what this computer would have chosen."""
    world.plan("mac", facts=GOOD_MAC.replace("none\nours", "Stopped 60123 3 5368709120\nours"))
    world.plan("mini")
    world.do("add", "mini", "me@mac", "--yes")
    text = (world.home / ".config/workshed/config.toml").read_text()
    assert "port = 60123" in text and "cpus = 3" in text and "memory = 5" in text and not (world.folder / "created").exists()


def test_jobs_of_another_computer_are_not_ended(world):
    world.machine("a", jobs="2", facts=GOOD_MAC.replace("none\nours", "Running 60022 4 4294967296\nours"))
    assert "2 jobs of another computer" in world.do("remove", "a", "--yes", code=1)[1]
    assert "2 jobs of another computer" in world.do("update", "a", code=1)[1]
    assert not [x for x in world.log() if x.startswith(("a delete", "a stop", "a setup"))]


def test_a_box_that_says_nothing_is_not_taken_for_an_idle_one(world):
    """It may be busy with another computer's jobs."""
    world.machine("a", jobs="nonsense", facts=GOOD_MAC.replace("none\nours", "Running 60022 4 4294967296\nours"))
    for words in (["remove", "a", "--yes"], ["update", "a"]):
        assert "does not say whether" in world.do(*words, code=1)[1]
    assert not [x for x in world.log() if x.startswith(("a delete", "a stop", "a setup"))]


def test_allow_is_read_from_the_folder_it_is_typed_in(world):
    world.machine("a")
    world.put(".env", "A=1")
    world.put("web/.env", "B=2")
    _, err = world.run("sh", "-c", "cat .env; [ ! -e ../.env ]", opts=["--allow", ".env"], cwd=world.top / "web")
    assert "1 files go although a rule holds such ones back: web/.env" in err
    assert "no such file" in world.run("true", opts=["--allow", "nope"], code=125)[1]


def test_a_closed_terminal_ends_a_job_tidily(world):
    world.machine("a")
    mark = world.folder / "runs"
    p = world.start("run", "--get", "out", "--into", "back", "--", "sh", "-c", f"date > {mark}; sleep 60")
    until(mark.exists)
    p.send_signal(signal.SIGHUP)
    assert p.wait(20) == 130 and not list(world.top.glob(".workshed-*"))


def test_results_do_not_follow_a_link(world):
    world.machine("a")
    (world.folder / "elsewhere").mkdir()
    os.symlink(world.folder / "elsewhere", world.top / "workshed-out")
    assert "is a link" in world.run("true", opts=["--get", "a.txt"], code=125)[1] and not list((world.folder / "elsewhere").iterdir())


def test_off_and_on(world):
    world.machine("a")
    world.do("off", "a", "I", "need", "it")
    assert "I need it" in world.run("true", code=75)[1] and "I need it" in world.do("machines")[0]
    world.do("on", "a")
    world.run("true")
    world.do("off", "a", "--now")
    assert "a stop ok" in world.log()


def test_remove(world):
    world.machine("a", delete=["fails", "ok"])
    assert "--forget" in world.do("remove", "a", "--yes", code=1)[1]
    world.do("remove", "a", "--yes")
    assert "machines.a" not in (world.home / ".config/workshed/config.toml").read_text()
    assert "no machine" in world.run("true", code=75)[1]


def test_wrong_words(world):
    for words in (["run"], ["run", "--get", "/etc", "--", "x"], ["run", "--into", "x", "--", "x"], ["nope"], ["ps", "--", "x"], ["add", "Mini", "x"],
                  ["add", "mini", "-oProxyCommand=x"], ["run", "--on", "nope", "--", "x"]):
        assert world.start(*words).wait(20) == 125, words
