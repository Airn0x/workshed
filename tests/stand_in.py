"""Stands in for `ssh` in the tests: answers like a machine and the box on it, with the box's real code but without its jail.

The folder WORLD holds one file per machine, <name>.json: for each kind of question a list of what happens, one after the other;
the last one repeats. What was asked is written to WORLD/log.
"""
import importlib.util
import json
import os
import struct
import sys
import time
from pathlib import Path

ROOT, WORLD = Path(__file__).resolve().parent.parent, Path(os.environ["WORLD"])
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location("box", ROOT / "workshed/box/box.py")
box = importlib.util.module_from_spec(spec)
spec.loader.exec_module(box)


def turn(name: str, kind: str) -> str:
    file = WORLD / f"{name}.json"
    plan = json.loads(file.read_text())
    now, *rest = plan.get(kind, ["ok"])
    if rest:
        plan[kind] = rest
        file.write_text(json.dumps(plan))
    with open(WORLD / "log", "a") as f:
        f.write(f"{name} {kind} {now}\n")
    return now


def gone(why="ssh: connect to host: Connection timed out"):
    print(why, file=sys.stderr)
    sys.exit(255)


def machine(name: str, words: str):
    """The machine itself: only the fixed words are known here, as on a real one nothing else is ever sent."""
    from workshed import machines
    if words == machines.line(machines.FACTS):
        now = turn(name, "facts")
        return gone("Permission denied (publickey).") if now == "denied" else print(f"Welcome!\n{machines.BEGIN}\n{now}")
    kind = next((k for k, v in machines.LIMA.items() if words == machines.line(v)), None)
    if kind is None and "limactl create" in words:
        kind = "create"
        (WORLD / "created").write_text(words)
    if kind is None:
        sys.exit(f"a word nobody should send: {words}")
    if kind == "setup":
        (WORLD / "setup.tar").write_bytes(sys.stdin.buffer.read())
    now = turn(name, kind)
    if now == "away":
        gone()
    if now == "fails":
        sys.exit("it went wrong")
    print(f"Welcome!\n{machines.BEGIN}")         # what somebody's login shell says first is no answer
    if kind == "jobs":
        print(json.dumps({"jobs": 0 if now == "ok" else int(now)}))
    if kind == "state":
        print("Running\n60%" if now == "ok" else now)
    elif kind == "hostkey":
        print("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIexample box")
    elif kind == "setup":
        print("all of it\nnode v1, 4 cores")
    return None


def room(name: str):
    now = turn(name, "room")
    if now == "away":
        gone()
    print(json.dumps({"mem_mb": 4000, "mem": 3000, "cpus": 4, "all": [4000, 5.0], "cpu_free": 5.0, "disk_free_gb": 30, "box": "x",
                      "updates_days": 1, "jobs": 0}))


def run(name: str):
    now = turn(name, "run")
    if now == "away":
        gone()
    head = json.loads(box.frame(1 << 20)[1])
    with open(WORLD / "heads", "a") as f:
        f.write(json.dumps(head | {"machine": name}) + "\n")
    if now in ("full", "never"):
        box.send("R", {"why": "no room: 3 running" if now == "full" else "made for others", "never": now == "never"})
        sys.exit(75)
    if now in ("lost", "memory", "time"):                   # it began, and then
        job = json.loads(box.frame(64 << 20)[1])
        box.send("N", list(job["files"]))
        while box.frame(64 << 20)[0] != "E":
            pass
        gone("client_loop: send disconnect") if now == "lost" else sys.exit({"memory": 137, "time": 124}[now])
    if now.startswith("evil"):                              # a job that writes its own answer
        box.frame(64 << 20)
        box.send("N", [])
        while box.frame(64 << 20)[0] != "E":
            pass
        path = now.split(" ", 1)[1]
        if path == "nonsense":
            os.write(1, b"X" + struct.pack(">I", 3) + b"[1]")
            sys.exit()
        box.send("F", {"path": "out/fine.txt"})
        box.send("D", b"fine")
        box.send("F", {"path": path, "x": True})
        box.send("D", b"evil")
        box.send("X", {"exit": 0, "seconds": 1, "peak_mb": 5, "load": 1, "arch": "x", "got": 2, "old": 0, "links": 0, "missed": 0, "why": ""})
        sys.exit()
    here = WORLD / "box" / f"{name}-{head['copy']}"
    here.mkdir(parents=True, exist_ok=True)
    os.environ |= {"STATE_DIRECTORY": str(here), "HOME": str(here / "home")}
    os.geteuid = lambda: 1000                               # the tests may run as root, a job never does
    box.memory = lambda group: head["mem"] // 3
    box.own_group, box.idle_seconds = lambda: WORLD, time.monotonic         # a Mac, where these tests run too, counts otherwise
    if now == "slow":
        time.sleep(3)
    box.inner()


if __name__ == "__main__":
    asked, name = sys.argv[1:], None
    if "-G" in asked:
        print(f"hostname 127.0.0.1\nport 22\nuser me\nhost {asked[-1]}")
    elif "root@box" in asked:
        name = next(a.split("workshed-", 1)[1] for a in asked if a.startswith("HostKeyAlias="))
        {"run": run, "room": room}[asked[-1]](name)
    else:
        machine(asked[-2].split("@")[-1], asked[-1])
