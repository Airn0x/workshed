"""What does not need a machine: addresses, versions, what is said about a machine that does not fit."""
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

from workshed import config, machines, queue

BOX = {"extras": ["postgres", "browsers"], "packages": ["ffmpeg"], "blocked": ["203.0.113.0/24"]}


@pytest.fixture(autouse=True)
def own_home(tmp_path, monkeypatch):
    for name in ("XDG_CONFIG_HOME", "XDG_STATE_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))


def test_both_halves_compute_the_same_version(tmp_path):
    spec = importlib.util.spec_from_file_location("box", machines.BOX / "box.py")
    box = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(box)
    for name in ("box.py", "setup.sh"):
        (tmp_path / name).write_bytes((machines.BOX / name).read_bytes())
    (tmp_path / "want.json").write_bytes(machines.want(BOX))
    box.HERE = tmp_path
    assert box.version() == machines.version(BOX) == machines.version(BOX | {"extras": ["browsers", "postgres"]})
    assert machines.version(BOX) != machines.version(BOX | {"packages": []})


def test_the_machines_own_public_networks():
    linux = "    inet 127.0.0.1/8 scope host lo\n    inet 198.51.100.77/24 brd 198.51.100.255 scope global eth0\n    inet 192.168.1.4/24 brd x\n"
    mac = "\tinet 127.0.0.1 netmask 0xff000000\n\tinet 203.0.113.9 netmask 0xfffffff0 broadcast 203.0.113.15\n\tinet 100.101.1.1 --> 100.101.1.1 netmask 0xffffffff\n"
    assert machines.own_networks(linux) == ["198.51.100.0/24"] and machines.own_networks(mac) == ["203.0.113.0/28"]
    assert machines.own_networks("inet 198.51.100.7") == ["198.51.100.7/32"]             # the address the internet sees
    assert machines.own_networks("inet6 fe80::1/64\n") == []


def test_the_list_of_shut_addresses():
    """No address twice (the firewall refuses a list where two overlap), and none of the fixed ones is ever missing."""
    import ipaddress
    lines = machines.shut(["10.1.2.0/24", "203.0.113.0/24"], ["203.0.113.0/28"]).split()
    nets = [ipaddress.ip_network(x) for x in lines if ":" not in x]
    assert not any(a.overlaps(b) for a in nets for b in nets if a is not b)
    for address in ("192.168.1.1", "10.0.0.5", "172.17.0.1", "100.100.100.100", "169.254.169.254", "192.168.5.2", "203.0.113.200", "224.0.0.251"):
        assert any(ipaddress.ip_address(address) in n for n in nets), address
    assert not any(ipaddress.ip_address("1.1.1.1") in n for n in nets) and set(machines.SHUT6) <= set(lines)


def test_words_that_every_login_shell_takes(tmp_path):
    """One quoted word after sh -c, and a mark before the answer."""
    said = subprocess.run(["sh", "-c", machines.line("""printf '%s\\n' "it's fine" $((1 + 1))""")], capture_output=True, text=True)
    assert said.stdout == f"{machines.BEGIN}\nit's fine\n2\n" and not said.stderr
    for words in (machines.FACTS, *machines.LIMA.values()):
        assert subprocess.run(["sh", "-n", "-c", words], capture_output=True).returncode == 0 and "\n" not in words


@pytest.mark.parametrize("status, ours, jobs, deleted", [
    ("Running", True, '{"jobs": 3}', True), ("Stopped", True, '{"jobs": 0}', True), ("Stopped", False, '{"jobs": 0}', False),
    ("Broken", True, "", True), ("", False, '{"jobs": 0}', False), ("silent", False, "", False)])
def test_what_lima_does_not_say_counts_as_no(tmp_path, status, ours, jobs, deleted):
    """status "": there is no box. "silent": Lima itself does not work there, so nobody knows."""
    (tmp_path / "box").mkdir()
    if ours:
        (tmp_path / "box" / machines.OURS).touch()
    lima = tmp_path / "limactl"
    lima.write_text(f"""#!/bin/sh
[ "{status}" = silent ] && exit 1
case "$*" in
  *Status*) [ -n "{status}" ] && echo "{status}" ;;
  *Dir*) [ -n "{status}" ] && echo "{tmp_path}/box" ;;
  "list -q") echo other; [ -z "{status}" ] || echo workshed ;;
  shell*) echo '{{"jobs": 3}}' ;;
  delete*) touch "{tmp_path}/deleted" ;;
esac
""")
    lima.chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin"}
    assert subprocess.run(["sh", "-c", machines.LIMA["jobs"]], capture_output=True, text=True, env=env).stdout.strip() == jobs
    done = subprocess.run(["sh", "-c", machines.LIMA["delete"]], capture_output=True, text=True, env=env)
    assert (tmp_path / "deleted").exists() is deleted and (done.returncode == 0) is (deleted or not status)


def test_battery(tmp_path):
    """A laptop's own battery counts when it is in use; the one of a mouse does not."""
    def plug(**files):
        folder = tmp_path / str(len(list(tmp_path.iterdir())))
        for name, body in files.items():
            (folder / "BAT0").mkdir(parents=True, exist_ok=True)
            (folder / "BAT0" / name).write_text(f"{body}\n")
        words = machines.PLUG.replace("command -v pmset", "false").replace("/sys/class/power_supply", str(folder))
        return subprocess.run(["sh", "-c", words], capture_output=True, text=True).stdout.strip()
    assert plug(type="Battery", status="Discharging") == "battery" and plug(type="Battery", status="Discharging", scope="Device") == ""
    assert plug(type="Battery", status="Charging") == plug(type="Mains", online="0") == plug() == ""


def test_when_a_box_counts_as_stuck(monkeypatch):
    m, now, says = {"name": "mini", "host": "me@mini"}, [1e9], [None]
    monkeypatch.setattr(machines, "others", lambda m: says[0])
    monkeypatch.setattr(machines.time, "time", lambda: now[0])
    real = machines.os.utime
    monkeypatch.setattr(machines.os, "utime", lambda p: real(p, (now[0], now[0])))

    def stuck(after=0):
        now[0] += after
        return machines.stuck(m)
    assert not stuck()                                      # silent for the first time
    real(config.state("run", "silent-mini"), (now[0], now[0]))
    assert not stuck(300) and stuck(400)                    # and for over ten minutes
    assert not stuck(5000)                                  # that is another time
    for says[0], result in ((0, True), (2, False)):         # it can still say so itself
        assert stuck() is result


def test_the_line_into_a_box():
    line = machines.to_box({"name": "mini", "host": "me@mini", "port": 60022}, "run")
    assert line[-2:] == ["root@box", "run"] and "StrictHostKeyChecking=yes" in line and "HostKeyAlias=workshed-mini" in line
    assert any(x.startswith("ProxyCommand=ssh ") and x.endswith("-W 127.0.0.1:60022 me@mini") for x in line)
    assert config.state("key").stat().st_mode & 0o77 == 0


def job(id, state="waiting", machine=None, mem=1000, load=1, asked=0, **more):
    return {"id": id, "state": state, "machine": machine, "mem": mem, "load": load, "asked": asked, "started": 0, "max": 9e9, "still": 0, "can": ["a"]} | more


def test_who_may_start(monkeypatch):
    monkeypatch.setattr(queue.time, "monotonic", lambda: 1000)
    a = {"name": "a", "mem": 3000, "cpus": 4, "all": [4000, 5]}
    me = job("me", asked=990)
    assert queue.no_place(a, me, []) is None
    assert "1 running" in queue.no_place(a, me, [job("x", "running", "a", mem=3500)])
    assert "no room" in queue.no_place(a, me, [job("x", "running", "a", load=4.5)])
    older, big = job("old", mem=1000, asked=900), job("big", mem=3000, asked=900)
    full = [job("x", "running", "a", mem=2500)]
    assert "others wait" in queue.no_place(a, me, [*full, older])
    assert queue.no_place(a, me, [*full, big]) is None                          # a small one slips past a big one
    assert "others wait" in queue.no_place(a, me, [*full, big | {"asked": 600}])      # but not for ever
    assert queue.no_place(a, me, [*full, older | {"still": 500}]) is None       # one that is frozen is not waited for


def test_what_a_command_gets():
    def ran(what, peak, exit=0, name="npm", load=1.0, project="p"):
        queue.remember({"what": what, "peak_mb": peak, "exit": exit, "name": name, "load": load, "project": project})
    assert queue.usual("x", "npm", "p", 2) == (0, 1.0)
    ran("x", 800)
    assert queue.usual("x", "npm", "p", 2) == (1100, 1.0)
    ran("x", 400, load=3)
    assert queue.usual("x", "npm", "p", 2)[1] == 2                              # never more than its --cpu
    ran("x", None, exit=137)
    assert queue.usual("x", "npm", "p", 2)[0] == 1100                           # what ran out of memory teaches nothing
    for _ in range(5):
        ran("y", 200)
    assert queue.usual("new", "npm", "p", 2)[0] == 600 and queue.usual("new", "npm", "other", 2)[0] == 0
    with open(config.state("history.jsonl"), "a") as f:
        f.write('{"cut sho')
    assert queue.usual("x", "npm", "p", 2)[0] == 1100


def test_the_line_that_fetches_lima_checks_it():
    f = {"os": "Linux", "arch": "aarch64", "vm": "1", "qemu": True, "lima": "-"}
    line = machines.unfit("me@box", f)
    assert "Linux-aarch64.tar.gz" in line and line.index(machines.LIMA_SUMS["aarch64"]) < line.index("sha256sum -c &&") < line.index("tar -xzf")


def test_the_readme_names_this_version():
    from workshed import __version__
    assert f"/workshed@v{__version__} " in (Path(__file__).parent.parent / "README.md").read_text()


def test_the_box_files_fit_together():
    text = (machines.BOX / "lima.yaml").read_text()
    assert "mounts: []" in text and "plain: true" in text and text.count("digest:") == text.count("location:") == 2 and "forwardAgent: false" in text
    assert json.loads(machines.want(BOX))["extras"] == ["browsers", "postgres"]
    assert Path(machines.BOX / "box.py").stat().st_size < 1 << 20
