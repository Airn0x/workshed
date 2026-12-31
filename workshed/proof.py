"""`workshed check`: a real job on your own machine tries to get out of its box, and you see what it reached.

It tries the addresses that matter in your network: the machine the box is on, this computer, your router, the place where rented
machines keep their keys. "No answer" would prove nothing, so a try only counts as shut when the box itself says no at once.
"""
import contextlib
import json
import re
import socket
import subprocess
import tempfile
from ipaddress import ip_address, ip_network
from pathlib import Path
from types import SimpleNamespace

from . import machines
from .config import Stop

# Runs in the job. For each address: open (somebody answered, a "connection refused" is an answer too), shut (the box said no
# before anything left it), or silent.
PROBE = """\
import errno, json, os, socket, subprocess, sys
def reach(host, port):
    try:
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        with socket.socket(family, socket.SOCK_STREAM) as s:
            s.settimeout(5)
            s.connect((host, port))
        return "open"
    except ConnectionRefusedError:
        return "open"
    except socket.gaierror:
        return "no name"
    except OSError as e:
        # The job's own network says "not permitted". "Unreachable" can also come from a router far away, so it counts only for
        # what never leaves the box: its own address, and IPv6, which a job does not have.
        far = (errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EADDRNOTAVAIL)
        if e.errno in (errno.EACCES, errno.EPERM) or e.errno in far and (":" in host or host == asked["box"]):
            return "shut"
        return "far" if e.errno in far else "silent"
def reads(path):
    try:
        os.listdir(path) if os.path.isdir(path) else open(path).read(1)
        return True
    except OSError:
        return False
def copies():               # other projects' copies in this box that can be opened from here; their names alone, plain numbers, may be seen
    own = os.path.basename(os.environ.get("STATE_DIRECTORY", ""))
    for top in ("/var/lib/workshed", "/var/lib/private/workshed"):
        try:
            names = os.listdir(top)
        except OSError:
            continue
        yield from (f"{top}/{n}" for n in names if n != own and reads(f"{top}/{n}"))
def public():               # the address your network has on the internet: a router often shows its own pages there to those inside
    try:
        said = subprocess.run(["curl", "-4", "-fsS", "-m", "8", asked["ask"]], capture_output=True, text=True).stdout
        own = next(x[3:] for x in said.splitlines() if x.startswith("ip="))
        return [[own, port, reach(own, port)] for port in (80, 443)]
    except (OSError, StopIteration):
        return []
asked = json.load(open("ask.json"))
out = {"public": public(), "reach": [reach(h, p) for h, p in asked["reach"]], "root": os.geteuid() == 0,
       "reads": [*(p for p in asked["reads"] if reads(p)), *copies(), *("/dev/shm/" + n for n in os.listdir("/dev/shm"))],
       "caps": [x.split()[1] for x in open("/proc/self/status") if x.startswith(("CapEff", "CapBnd"))]}
json.dump(out, open("answer.json", "w"))
"""
INTERNET = ("github.com", 443)
OWN = "10.213.255.1"                        # the box, as its jobs see it (NAMES in box.py)
TAILNET = ip_network("100.64.0.0/10")        # no router stands there
FILES = ("/root", "/etc/ssh/ssh_host_ed25519_key", "/etc/shadow", "/run/workshed", "/mnt/lima-cidata")


def address_of(m: dict) -> tuple:
    """Where ssh really goes for this machine: (address, port), after ~/.ssh/config had its say."""
    r = subprocess.run(["ssh", "-G", m["host"]], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    said = dict(line.split(" ", 1) for line in r.stdout.splitlines() if " " in line)
    host, port = said.get("hostname", m["host"].split("@")[-1]), int(said.get("port", 22))
    with contextlib.suppress(OSError):
        return socket.gethostbyname(host), port
    return host, port


def own_address(towards: str) -> str | None:
    """Which address of this computer would be used to reach another one. Nothing is sent."""
    with contextlib.suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((towards, 9))
        return s.getsockname()[0]
    return None


def places(m: dict) -> list:
    """-> [(what it is, address, port)], all of which a job must not reach."""
    host, port = address_of(m)
    if host.startswith("127."):                             # the machine is this computer; in a job, 127.0.0.1 is the job itself
        host = own_address("192.0.2.1") or host
    out = [(f"{m['name']} itself", host, port), (f"{m['name']}, from inside its box", "192.168.5.2", 22),
           (f"the box's own door on {m['name']}", "192.168.5.2", m["port"])]
    # how this computer gets to the machine, and to the internet: over a tailnet or a VPN that is not the same address
    mine = [x for x in dict.fromkeys((own_address(host), own_address("192.0.2.1"))) if x and not x.startswith("127.")]
    out += [("this computer", x, 22) for x in mine if x != host]
    out += [("your router, probably", re.sub(r"\d+$", "1", x), 80) for x in mine if ip_address(x) not in TAILNET]
    return [*out, ("a tailnet", "100.100.100.100", 53), ("a rented machine's keys", "169.254.169.254", 80),
            ("this box's own ssh", OWN, 22), ("anything over IPv6", "2606:4700:4700::1111", 443)]


def prove(name: str, cfg: dict) -> int:
    """Runs the probe as a job on this machine and says line by line what came of it. -> 0 all as promised, 1 not, or not all could be tried."""
    from .cli import run
    m = next((m for m in machines.ready(cfg) if m["name"] == name), None)
    if not m:
        raise Stop(f"{name} is not set up yet: workshed add {name}")
    shut = places(m)
    with tempfile.TemporaryDirectory(prefix="workshed-check-") as folder:
        top = Path(folder, "project")
        top.mkdir()
        (top / "probe.py").write_text(PROBE)
        (top / "ask.json").write_text(json.dumps({"reach": [INTERNET, *((h, p) for _, h, p in shut)], "reads": FILES, "ask": machines.ASK, "box": OWN}))
        subprocess.run(["git", "init", "-q", str(top)], check=True, capture_output=True)
        code = run(SimpleNamespace(dir=str(top), only=False, dry=False, env=[], name="check", on=name, cmd=["python3", "probe.py"],
                                   allow=[], get=["answer.json"], into=str(Path(folder, "answer")), mem=300, cpu=1, max=300, wait=600,
                                   clean=True, once=False), cfg)
        if code:
            raise Stop(f"the check did not run on {name}, so nothing is proved", code)
        said = json.loads(Path(folder, "answer", "answer.json").read_text())
    good, tried = True, bool(said["public"])

    def line(fine: bool, what: str, result: str):
        nonlocal good
        good &= fine
        print(f"  {'ok ' if fine else 'BAD'}  {what:<44} {result}")
    print(f"{name}: a job in its box tried to reach")
    first, *others = said["reach"]
    line(first == "open", f"the internet ({INTERNET[0]})", "reached, as it should" if first == "open" else f"{first}: jobs cannot install anything")
    if not said["public"]:
        print("       your public address: could not be found out, so it was not tried")
    for (what, host, port), got in [*zip(shut, others, strict=True), *((("your public address", h, p), got) for h, p, got in said["public"])]:
        if got == "no name":                                # a jump host may know it, the box does not
            print(f"       {what} ({host}:{port}): its name is unknown there, so it was not tried. Try it with its address under `host`")
            tried = False
            continue
        line(got == "shut", f"{what} ({host}:{port})", {
            "shut": "shut", "open": "REACHED", "silent": "not shut: it only did not answer", "far": "not shut: the no did not come from the box"}.get(got, got))
    if any(got != "shut" for *_, got in said["public"]):
        print(f"       Your public address may have changed:  workshed update {name}  shuts the new one")
    line(not said["root"] and all(int(c, 16) == 0 for c in said["caps"]), "rights in the box", "none, a throw-away user")
    line(not said["reads"], "files of the box and other jobs", "shut" if not said["reads"] else f"READS {', '.join(said['reads'])}")
    if good and not tried:
        print("What was tried is as promised, but not everything could be tried: see above.")
        return 1
    print("All as promised." if good else "NOT as promised: use no code you do not trust on this machine, and please report the lines above.")
    return 0 if good else 1
