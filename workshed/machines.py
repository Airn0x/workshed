"""The machines: how they are reached, and how the box on one is made, woken, changed and deleted.

On a machine itself only fixed words are ever run (`LIMA`), through your own ssh, exactly as if you typed them: they make, start,
stop and delete the one box called `workshed`, and read a few numbers. Everything else happens inside that box, through a door
that opens with a key of its own and starts box.py only.
"""
import contextlib
import fcntl
import hashlib
import io
import ipaddress
import json
import os
import re
import shlex
import subprocess
import sys
import tarfile
import time
from pathlib import Path

from . import queue
from .config import Stop, config_file, state, write
from .queue import plain

BOX = Path(__file__).resolve().parent / "box"
SILENT_S = 600                              # a box that says nothing for so long is stuck, not busy
DOWN_S, WAKING_S, WAKE_FREE = 45, 400, 20   # a box on its way down; nobody needs longer to wake one; % of memory that must be free
# Addresses no job may reach: this network, private and home networks, tailnets (100.64/10), cloud metadata (169.254/16, and
# Azure's), test and multicast ranges, and the ways IPv6 has to write the same. blocked in the settings and the machine's own networks come on top.
SHUT4 = ("0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "168.63.129.16/32", "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24",
         "192.168.0.0/16", "198.18.0.0/15", "224.0.0.0/3")
SHUT6 = ("fc00::/7", "fe80::/10", "ff00::/8", "64:ff9b::/96", "::ffff:0.0.0.0/96")


class Busy(Exception):
    """Nothing ran on this machine. away: it cannot be reached (not merely full); never: it will not take this job later either."""
    def __init__(self, why, away=False, never=False):
        super().__init__(why)
        self.away, self.never = away, never


def say(text):
    with contextlib.suppress(OSError):
        print(f"workshed: {text}", file=sys.stderr, flush=True)


# ---------- the words for a machine ----------

SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ControlMaster=no", "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4"]
PATHS = "export PATH=/opt/homebrew/bin:/home/linuxbrew/.linuxbrew/bin:/usr/local/bin:$HOME/.local/bin:$HOME/bin:$PATH; "
ASK = "https://www.cloudflare.com/cdn-cgi/trace"        # says from which address one comes (`add`, `update` and `check` ask it)
BEGIN = "=workshed="                        # what a login shell prints by itself stands before it
FREE = ("if command -v memory_pressure >/dev/null; then memory_pressure | tail -1 | grep -oE '[0-9]+%'; else "
        "awk '/^MemTotal/{t=$2} /^MemAvailable/{a=$2} END{print int(100*a/t)\"%\"}' /proc/meminfo; fi; ")
PLUG = ("if command -v pmset >/dev/null; then pmset -g batt | grep -q \"'Battery Power'\" && echo battery; else "
        "for p in /sys/class/power_supply/*; do [ \"$(cat $p/type 2>/dev/null)\" = Battery ] && "        # not a mouse's
        "[ \"$(cat $p/scope 2>/dev/null)\" != Device ] && [ \"$(cat $p/status 2>/dev/null)\" = Discharging ] && echo battery && break; "
        "done; fi; true")
OURS = "made-by-workshed"                   # this file beside a box says that it is one of ours: no other one is touched
LIMA_URL = "https://github.com/lima-vm/lima/releases/download/v2.3.2/lima-2.3.2-Linux-{}.tar.gz"
LIMA_SUMS = {"x86_64": "3abeb717581deae347d8ef0ae3e27483ece12b21416000774f6865008dafe399",            # of the Lima for Linux that `add` names
             "aarch64": "18cd5294b3433342c7063e953c3480f1cfbad1d623da190e4a6efacf8e8acac0"}
PLACE = "$(limactl list workshed --format '{{.Dir}}' 2>/dev/null)"
STATUS, INSIDE = "$(limactl list workshed --format '{{.Status}}' 2>/dev/null)", "limactl shell --workdir / workshed "
NO_BOX = 'l="$(limactl list -q 2>/dev/null)" && ! printf "%s\\n" "$l" | grep -qx workshed'          # Lima answers, and has none: silence is no answer
LIMA = {"state": f"s={STATUS}; echo ${{s:-none}}; " + FREE + PLUG,
        "start": "nice -n 10 limactl start --tty=false workshed",
        "restart": "limactl stop --force workshed; nice -n 10 limactl start --tty=false workshed",
        "stop": f'[ "{STATUS}" = Stopped ] || limactl stop workshed',
        "setup": INSIDE + "sudo bash -c 'rm -rf /root/new; mkdir -m 700 /root/new; tar -C /root/new --no-same-owner -xf - && "
                 "bash /root/new/setup.sh /root/new'",
        "hostkey": INSIDE + "cat /etc/ssh/ssh_host_ed25519_key.pub",
        # 0 only for a box that is switched off or not there. Any other state may be one in which jobs run.
        "jobs": f"""s="{STATUS}"; if [ "$s" = Running ]; then {INSIDE}sudo /opt/workshed/box.py room; """
                f"""elif [ "$s" = Stopped ] || {{ [ -z "$s" ] && {NO_BOX}; }}; then echo '{{"jobs": 0}}'; else exit 1; fi""",
        "delete": f'd="{PLACE}"; if [ -n "$d" ] && [ -e "$d/{OURS}" ]; then limactl delete --force workshed; elif [ -z "$d" ] && {NO_BOX}; '
                  'then echo "it was gone already"; else echo "Lima there does not say that the box called workshed was made by this '
                  'program: it stays" >&2; exit 1; fi'}


def line(words: str) -> str:
    """The same for every login shell there, also fish."""
    return "exec sh -c " + shlex.quote(f"echo {BEGIN}; {PATHS}{words}")


def on(m: dict, words: str, timeout: float = 25, **more) -> subprocess.CompletedProcess:
    """Runs fixed words on the machine itself, through your own ssh with your own settings and keys."""
    if "input" not in more:
        more["stdin"] = subprocess.DEVNULL
    try:
        r = subprocess.run([*SSH, m["host"], line(words)], stdout=subprocess.PIPE, stderr=more.pop("stderr", subprocess.PIPE),
                           timeout=timeout, **more)
        r.stdout = r.stdout.partition(f"{BEGIN}\n".encode())[2] if BEGIN.encode() in r.stdout else b""
        return r
    except FileNotFoundError:
        raise Stop("ssh is not installed here") from None


def words(r) -> str:
    return plain((r.stderr or r.stdout or b"").decode(errors="replace").strip()[-400:], 400)


def key() -> Path:
    """The key for the doors of the boxes, made once. It opens box.py in a box, and nothing on any machine."""
    file = state("key")
    if not file.exists():
        r = subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "workshed", "-f", str(file)], capture_output=True)
        if r.returncode:
            raise Stop(f"ssh-keygen did not make a key: {words(r)}")
    return file


def to_box(m: dict, verb: str) -> list[str]:
    """The ssh line into the box: through the machine to the box's door, which only listens on the machine's own localhost."""
    jump = " ".join([*SSH, "-W", f"127.0.0.1:{m['port']}", m["host"]])
    return [*SSH, "-F", "none", "-i", str(key()), "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none",
            "-o", "StrictHostKeyChecking=yes", "-o", f"HostKeyAlias=workshed-{m['name']}",
            "-o", f"UserKnownHostsFile={quoted(state('known_hosts'))}", "-o", "GlobalKnownHostsFile=/dev/null",
            "-o", f"ProxyCommand={jump}", "root@box", verb]


def quoted(path: Path) -> str:
    return f'"{path}"' if " " in str(path) else str(path)


# ---------- what a box is made of ----------

def want(box: dict) -> bytes:
    return json.dumps({k: sorted(set(box[k])) for k in ("extras", "packages", "blocked")}, sort_keys=True).encode()


def version(box: dict) -> str:
    """Of box.py, setup.sh and what is installed; box.py computes the same. A box with another one takes no job."""
    return hashlib.sha256((BOX / "box.py").read_bytes() + (BOX / "setup.sh").read_bytes() + want(box)).hexdigest()[:12]


def shut(blocked: list, own: list) -> str:
    """Every address no job may reach, none of them twice: the fixed ones, `blocked`, and the machine's own networks."""
    nets = [ipaddress.ip_network(x) for x in (*SHUT4, *blocked, *own)]
    return "".join(f"{x}\n" for x in (*ipaddress.collapse_addresses(nets), *SHUT6))


def own_networks(text: str) -> list[str]:
    """From what `ip` or `ifconfig` says: the IPv4 networks this machine is in, as far as they are public addresses. A job's
    connection to one of those would come from the machine itself, past its firewall."""
    out = set()
    for line in text.splitlines():
        words = line.split()
        if words[:1] != ["inet"]:
            continue
        address, _, bits = words[1].partition("/")                      # Linux:  inet 1.2.3.4/24 ...
        if "netmask" in words:                                          # a Mac:  inet 1.2.3.4 netmask 0xffffff00 ...
            bits = int(words[words.index("netmask") + 1], 16).bit_count()
        net = ipaddress.ip_network(f"{address}/{max(int(bits or 32), 16)}", strict=False)
        if not any(net.subnet_of(ipaddress.ip_network(known)) for known in (*SHUT4, "127.0.0.0/8")):
            out.add(str(net))
    return sorted(out)


# ---------- waking ----------

def pinned(m: dict, said: str):
    """ssh refuses a box that shows another key than the one written down for it: waking cannot help."""
    if "Host key verification failed" in said or "REMOTE HOST IDENTIFICATION HAS CHANGED" in said:
        raise Busy(f"its box shows another identity than the one written down here (workshed update {m['name']})", never=True)


def room(m: dict) -> dict:
    """What the box says about itself; raises Busy when there is no answer."""
    try:
        r = subprocess.run(to_box(m, "room"), capture_output=True, timeout=25, stdin=subprocess.DEVNULL)
        pinned(m, r.stderr.decode(errors="replace"))
        said = json.loads(r.stdout)
        state("run", f"silent-{m['name']}").unlink(missing_ok=True)
        return said
    except subprocess.TimeoutExpired:
        raise Busy("no answer from its box", away=True) from None
    except ValueError:
        raise Busy(f"no answer from its box, asleep or away ({words(r)[-120:] or 'it said nothing'})", away=True) from None


def wake(m: dict, anyway=False):
    """Starts the box when it is asleep and the machine can spare the memory. One program at a time does it, the others come back
    in some seconds; when it fails, nobody tries again for a minute. anyway: for `update`, whatever the marks say."""
    with open(state("run", f"wake-{m['name']}.lock"), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if time.time() - os.fstat(lock.fileno()).st_mtime < WAKING_S:      # else that one is frozen
                raise Busy("another job is waking its box") from None
        os.utime(lock.fileno())
        if reason := None if anyway else queue.off(m["name"]) or queue.away(m["name"]):
            raise Busy(reason, away=True)
        try:
            start(m)
        except Busy as e:
            if e.away:
                queue.found_away(m["name"], e)          # before the next one gets the lock
            raise


def others(m: dict) -> int | None:
    """How many jobs run in the box, also those of other computers; asked on the machine itself. None: it says nothing."""
    try:
        return int(json.loads(on(m, LIMA["jobs"], timeout=20).stdout)["jobs"])
    except (subprocess.TimeoutExpired, ValueError, LookupError, TypeError):
        return None


def alone(m: dict):
    """Stops here when jobs of another computer run in the box, or when nobody can tell."""
    if (n := others(m)) != 0:
        raise Stop((f"{n} jobs of another computer run on {m['name']}: wait for them. " if n else
                    f"the box on {m['name']} does not say whether another computer's jobs run in it. ") +
                   f"workshed off {m['name']} --now  ends whatever runs there; if that does not help, typed on it:  limactl stop --force workshed", 1)


def stuck(m: dict) -> bool:
    """Whether a box that runs and gives no answer may be started again by force: when it can still say that it has no job, or when
    it has said nothing at all for SILENT_S. One that is only very busy, perhaps for another computer, must not lose its jobs."""
    if (n := others(m)) is not None:
        return n == 0
    mark, now = state("run", f"silent-{m['name']}"), time.time()
    with contextlib.suppress(OSError, ValueError):
        if now - mark.stat().st_mtime < SILENT_S:           # else that was another time
            since = float(mark.read_text())
            os.utime(mark)
            return now - since > SILENT_S
    mark.write_text(str(now))
    return False


def start(m: dict):
    """A box that is on its way down is waited for; one that is not off, never answers and has no job is started again (`stuck`)."""
    end = time.monotonic() + DOWN_S
    while True:
        try:
            r = on(m, LIMA["state"])
        except subprocess.TimeoutExpired:
            raise Busy("it does not answer", away=True) from None
        if r.returncode:
            raise Busy(f"it cannot be reached: {words(r).split('. ')[-1][:120] or 'no answer'}", away=True)
        status, _, rest = r.stdout.decode(errors="replace").strip().partition("\n")
        if status == "none":
            raise Busy(f"there is no box on it (workshed add {m['name']})", away=True)
        if status != "Running" or time.monotonic() > end:
            break
        try:
            room(m)
            return                          # it is up: somebody else woke it
        except Busy as e:
            if e.never:
                raise
        time.sleep(1)
    if queue.there(m, queue.jobs()) or status != "Stopped" and not stuck(m):
        raise Busy("its box does not answer", away=True)
    free = int((re.search(r"(\d+)%", rest) or [0, 0])[1])
    if "battery" in rest and not m["on_battery"]:
        raise Busy("its box is asleep and the machine runs on battery", away=True)
    if free < WAKE_FREE:
        raise Busy(f"its box is asleep and the machine needs its memory itself ({free}% free)", away=True)
    say(f"waking the box on {m['name']}")
    try:
        r = on(m, LIMA["start" if status == "Stopped" else "restart"], timeout=WAKING_S - 60)
    except subprocess.TimeoutExpired:
        raise Busy("its box did not start in time", away=True) from None
    if r.returncode:
        raise Busy(f"its box did not start: {words(r)[-200:]}", away=True)


# ---------- adding, updating, removing ----------

FACTS = ("uname -s; uname -m; (sysctl -n hw.ncpu hw.memsize 2>/dev/null || { nproc; awk '/^MemTotal/{print $2*1024}' /proc/meminfo; });"
         " df -Pk ~ | awk 'END{print int($4/1048576)}'; command -v limactl >/dev/null && limactl --version | awk '{print $NF}' || echo -;"
         " if [ \"$(uname -s)\" = Darwin ]; then [ \"$(sw_vers -productVersion | cut -d. -f1)\" -ge 13 ] && sysctl -n kern.hv_support ||"
         " echo old; elif [ -w /dev/kvm ]; then echo 1; elif [ -e /dev/kvm ]; then echo closed; else echo 0; fi;"
         " command -v qemu-img >/dev/null && echo 1 || echo 0; "
         "s=$(limactl list workshed --format '{{.Status}} {{.SSHLocalPort}} {{.CPUs}} {{.Memory}}' 2>/dev/null); echo ${s:-none};"
         f' d="{PLACE}"; [ -n "$d" ] && [ ! -e "$d/{OURS}" ] && echo foreign || echo ours;'
         " if [ \"$(uname -s)\" = Darwin ]; then ifconfig; else ip -4 addr; fi 2>/dev/null | grep 'inet ';"
         # the address your network has on the internet: a router often shows its own pages there to those inside
         f" curl -4 -fsS -m 8 {ASK} 2>/dev/null | sed -n 's/^ip=/seen inet /p'")


def facts(m: dict) -> dict:
    """What `add` has to know about a machine: numbers, and which programs are there."""
    try:
        r = on(m, FACTS)
    except subprocess.TimeoutExpired:
        raise Stop(f"{m['host']} did not answer within 25 seconds", 1) from None
    said = words(r)
    if r.returncode == 255:
        hint = "Log in once by hand to see its fingerprint and say yes" if "Host key verification failed" in said else \
            f"It must let you in without a password: ssh-copy-id {m['host']}" if "Permission denied" in said else \
            "Is it on, and does it accept ssh? On a Mac: System Settings, General, Sharing, Remote Login"
        raise Stop(f"`ssh {m['host']}` does not work: {said}\n{hint}.  Try it:  ssh {m['host']} true", 1)
    x = r.stdout.decode(errors="replace").splitlines()
    try:
        box, *size = x[8].split()
        has = {"port": int(size[0]), "cpus": int(size[1]), "memory": int(size[2]) >> 30} if len(size) == 3 else {}
        return {"os": x[0], "arch": x[1], "cpus": int(x[2]), "gb": round(int(x[3]) / 2**30), "disk_gb": int(x[4]), "lima": x[5], "vm": x[6],
                "qemu": x[7] == "1", "box": box, "has": has, "foreign": x[9] == "foreign",
                "own": own_networks("\n".join(row.removeprefix("seen ") for row in x[10:])),
                "seen": any(row.startswith("seen ") for row in x[10:])}
    except (IndexError, ValueError):
        raise Stop(f"{m['host']} is no Mac or Linux machine this knows: {plain(r.stdout.decode(errors='replace'), 200) or said}", 1) from None


def unfit(host: str, f: dict) -> str | None:
    """What is missing on a machine, with the lines that mend it."""
    if f["os"] not in ("Darwin", "Linux") or f["arch"] not in ("arm64", "aarch64", "x86_64"):
        return f"{f['os']} on {f['arch']} is not supported: a Mac, or Linux on a 64-bit Intel, AMD or ARM processor"
    if f["vm"] == "old":
        return "its macOS is too old for Lima's virtual machines: 13 (Ventura) or newer is needed"
    if f["vm"] == "0":
        return ("this machine cannot run virtual machines, and the box is one. " + (
            "It has no /dev/kvm: switch on virtualization (VT-x, AMD-V, SVM) in its BIOS. Most rented servers cannot do it"
            if f["os"] == "Linux" else "It is too old, or a virtual machine itself"))
    if f["vm"] == "closed":
        return f"your user there may not use /dev/kvm. On it:  sudo usermod -aG kvm $USER   then log out and in again ({host})"
    if f["os"] == "Linux" and not f["qemu"]:
        return ("QEMU is not installed there. On Ubuntu or Debian:  sudo apt install qemu-system qemu-utils\n"
                "on Fedora:  sudo dnf install qemu-kvm qemu-img     on Arch:  sudo pacman -S qemu-base")
    if f["lima"] == "-":
        return ("Lima is not installed there; it makes the box. " + (
            "On it:  brew install lima" if f["os"] == "Darwin" else
            "On it, one line (any Linux; it checks what it fetched and puts it into ~/.local):\n"
            f"  (cd $(mktemp -d) && curl -fsSLo lima {LIMA_URL.format(f['arch'])} && echo '{LIMA_SUMS[f['arch']]}  lima' | "
            "sha256sum -c && mkdir -p ~/.local && tar -xzf lima -C ~/.local)"))
    if int(re.match(r"v?(\d+)|", f["lima"])[1] or 0) < 2:
        return f"its Lima is too old ({f['lima']}): version 2 or newer is needed"
    if f["foreign"]:
        return ("Lima has a machine called workshed there that this program did not make: it stays as it is. Rename or delete it by hand "
                "(or, when it is what an interrupted `add` left:  limactl delete --force workshed)")
    if f["box"] == "none" and f["disk_gb"] < 20:
        return f"its disk has only {f['disk_gb']} GB free: 20 are needed to make the box"
    return None


def unseen(m: dict, f: dict):
    if not f["seen"]:
        say(f"careful: the address {m['name']} has on the internet could not be found out (is curl installed there?), so jobs may reach "
            "your router's own pages at it. Install curl there and run workshed update, or put that address under `blocked`")


def put_in(m: dict, box: dict, own: list):
    """Sends setup.sh and what it needs into the box and runs it there as root, then writes down the box's identity."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, body in (("setup.sh", (BOX / "setup.sh").read_bytes()), ("box.py", (BOX / "box.py").read_bytes()),
                           ("want.json", want(box)), ("shut", shut(box["blocked"], own).encode()),
                           ("door.pub", key().with_suffix(".pub").read_bytes())):
            info = tarfile.TarInfo(name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    try:
        r = on(m, LIMA["setup"], timeout=3600, input=buf.getvalue(), stderr=None)       # its progress goes to the screen
    except subprocess.TimeoutExpired:
        raise Stop(f"setup did not finish on {m['name']} within an hour: workshed update {m['name']} goes on", 1) from None
    if r.returncode:
        raise Stop(f"setup did not finish on {m['name']} (what it said stands above). It may be run again: workshed update {m['name']}", 1)
    say(f"{m['name']}: {plain(r.stdout.decode(errors='replace').strip().splitlines()[-1])}")
    # asked through the machine, not through the door it is for
    found = on(m, LIMA["hostkey"]).stdout.decode(errors="replace").split()[:2]
    if len(found) != 2 or found[0] != "ssh-ed25519":
        raise Stop(f"the box on {m['name']} did not tell its ssh identity", 1)
    pins, alias = state("known_hosts"), f"workshed-{m['name']}"
    old = [x for x in pins.read_text().splitlines() if x.split()[0] != alias] if pins.exists() else []
    write(pins, "\n".join([*old, " ".join([alias, *found])]) + "\n")


def sizes(m: dict, own: list):
    """Asks the box what a job may get, through its new door, and writes that down."""
    try:
        r = room(m)
    except Busy as e:
        raise Stop(f"the box on {m['name']} is set up, but this computer does not get through to it: {e}\nDoes another program use port "
                   f"{m['port']} there, or does its ssh forbid forwarding (AllowTcpForwarding)?", 1) from None
    write(state("machines", f"{m['name']}.json"), json.dumps(
        {"mem": r["mem"], "cpus": r["cpus"], "all": r["all"], "own": own, "made": {k: m[k] for k in ("cpus", "memory")}}))


def ready(cfg: dict) -> list[dict]:
    """The machines a job may go to: in the settings, and set up."""
    out = []
    for m in cfg["machines"].values():
        with contextlib.suppress(OSError, ValueError, KeyError):
            learned = json.loads(state("machines", f"{m['name']}.json").read_text())
            out.append(m | {"max_cpus": m["cpus"], "mem": learned["mem"], "cpus": learned["cpus"], "all": learned["all"]})
    return out


def yes(question: str) -> bool:
    if not sys.stdin.isatty():
        raise Stop("nothing was changed. The same line with --yes does it", 1)
    with contextlib.suppress(EOFError):
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    return False


def make(m: dict, box: dict, f: dict, agreed: bool, keep) -> None:
    """The plan, your yes, then the box. keep(m) writes the machine into the settings once it works."""
    if why := unfit(m["host"], f):
        raise Stop(f"{m['name']}: {why}", 1)
    joins = f["box"] != "none"
    if joins:                               # it is as it is: this computer only learns it
        m.update(f["has"])
    m["cpus"], m["memory"] = m["cpus"] or max(1, f["cpus"] // 2), m["memory"] or max(2, f["gb"] * 3 // 8)
    if not joins:
        m["disk"] = min(m["disk"], f["disk_gb"] - 5)
    if m["cpus"] > f["cpus"] or m["memory"] > f["gb"]:
        raise Stop(f"{m['name']} has {f['cpus']} cores and {f['gb']} GB: the box cannot get {m['cpus']} and {m['memory']}", 1)
    print(f"{m['name']}: {f['os']} {f['arch']}, {f['cpus']} cores, {f['gb']} GB memory, {f['disk_gb']} GB of disk free", flush=True)
    print("There is a workshed box on it already: this computer gets a key to it and updates it." if joins else
          f"This makes one Ubuntu virtual machine on it, called `workshed`: up to {m['cpus']} cores and {m['memory']} GB while a job "
          f"runs, {m['disk']} GB of disk at most, asleep after 5 minutes without a job.\nJobs run in there. They see no file of "
          f"{m['name']} and reach the internet, but not your network. `workshed remove {m['name']}` takes all of it away.", flush=True)
    if not (agreed or yes("Do it?")):
        raise Stop("nothing was changed", 1)
    if not joins:
        say("making the box (it fetches Ubuntu, about 250 MB)")
        try:
            r = on(m, f"limactl create --tty=false --name=workshed --cpus={m['cpus']} --memory={m['memory']} --disk={m['disk']} "
                   f"--set '.ssh.localPort = {m['port']}' - && touch \"{PLACE}/{OURS}\" && nice -n 10 limactl start --tty=false workshed",
                   timeout=1800, input=(BOX / "lima.yaml").read_bytes())
        except subprocess.TimeoutExpired:
            raise Stop(f"no end after 30 minutes, perhaps a slow line. The same `workshed add {m['name']}` goes on from there", 1) from None
        if r.returncode:
            raise Stop(f"the box did not start: {words(r)}\nWhat is there of it goes with, typed on {m['name']}:  "
                       "limactl delete --force workshed", 1)
    elif f["box"] != "Running":
        on(m, LIMA["start"], timeout=WAKING_S)
    keep(m)
    unseen(m, f)
    put_in(m, box, f["own"])
    sizes(m, f["own"])


def update(m: dict, box: dict):
    """Puts this version of the box and the current settings into it, also other cores and memory."""
    f = facts(m)
    if why := unfit(m["host"], f):
        raise Stop(f"{m['name']}: {why}", 1)
    if f["box"] == "none":
        raise Stop(f"there is no box on {m['name']}: workshed add {m['name']}", 1)
    if queue.there(m, queue.jobs()):
        raise Stop(f"a job runs on {m['name']}: wait for it, or workshed cancel it", 1)
    queue.found_away(m["name"], f"it is being updated (if that was cut off: workshed on {m['name']})", longer=3600)     # new jobs wait
    try:
        alone(m)
        made = {}
        with contextlib.suppress(OSError, ValueError, KeyError):
            made = json.loads(state("machines", f"{m['name']}.json").read_text())["made"]
        if made and any(m[k] and m[k] != made[k] for k in made):
            say(f"{m['name']}: its box gets {m['cpus']} cores and {m['memory']} GB")
            r = on(m, LIMA["stop"] + f"; limactl edit --tty=false --cpus={m['cpus']} --memory={m['memory']} workshed", timeout=180)
            if r.returncode:
                raise Stop(f"that did not work: {words(r)}", 1)
        try:
            wake(m, anyway=True)
        except Busy as e:
            if not e.never:                 # another identity than the one written down is what this mends
                raise Stop(f"{m['name']}: {e}", 1) from None
        unseen(m, f)
        put_in(m, box, f["own"])
        sizes(m, f["own"])
    finally:
        state("run", f"away-{m['name']}").unlink(missing_ok=True)


def forget(name: str):
    """What this computer knows about a machine."""
    for path in (state("machines", f"{name}.json"), state("off", name), state("run", f"away-{name}"),
                 state("run", f"silent-{name}")):
        path.unlink(missing_ok=True)
    pins = state("known_hosts")
    if pins.exists():
        write(pins, "".join(x + "\n" for x in pins.read_text().splitlines() if x.split()[0] != f"workshed-{name}"))


def named(cfg: dict, name: str) -> dict:
    if name not in cfg["machines"]:
        have = ", ".join(cfg["machines"]) or "none yet: workshed add <name> <user@address>"
        raise Stop(f"there is no machine {name} in {config_file()} ({have})")
    return cfg["machines"][name]
