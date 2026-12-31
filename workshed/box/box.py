#!/usr/bin/env python3
"""The runner in a box. The box's ssh door for jobs starts this file and nothing else.

One connection is one job, and the open connection is the job's lease: when it closes, for whatever reason (Ctrl-C, your
computer went to sleep, the line dropped), the job and every program it started are ended.

  box.py run     one job: reads the frames below from your computer, answers with frames
  box.py room    what is free here, as one line of JSON
  box.py idle    (timer, every minute) switches the box off after IDLE_S without a job
  box.py inner   inside the jail only: writes the copy, starts the command, sends its output back

Two halves on purpose. `run` is root: it reads one small header, decides whether the job fits, and starts the jail. `inner` has
no rights at all (a throw-away user that sees only its own folder): it does everything with bytes from outside, the list of
files, the files, the command. So nothing complicated is ever read as root.

A frame is 1 letter, 4 bytes length, the payload.
  to the box     H header (limits)   M what to run and the list of files   F a file begins   D a piece of it   E that was all
  from the box   R refused (never = it will not fit here later either)   N the files it needs   o e output
                 F D the files that come back   X how the command itself ended
The exit code of `run` says how the job ended when no X came, because a frame may be cut off in the middle:
  76 the lease ended or the box is going down   124 its time was up   137 its memory was
"""
import contextlib
import fcntl
import glob
import hashlib
import json
import os
import re
import select
import selectors
import shutil
import signal
import stat
import struct
import subprocess
import sys
import time
from pathlib import Path

HERE = Path("/opt/workshed")                # this file, setup.sh, want.json (what is installed), shut (addresses no job may reach)
RUN = Path("/run/workshed")                 # locks and the list of running jobs; gone after a restart, as it should be
USED = HERE / "used"                         # a mark for each copy: when it was used last
SLEEPS = Path("/etc/workshed-sleeps")       # only setup.sh makes it: this machine may switch itself off
STATE = "workshed"                          # /var/lib/workshed/<copy>-<n>: one folder per copy of a project
IDLE_S, KEEP_MB, DISK_FULL, DISK_OK = 300, 400, 75, 55      # idle seconds; memory never given to jobs; disk % limits
OLD_S = 14 * 86400                          # a copy nobody used for so long is deleted when the next job comes
NETS, NAMES = 250, "10.213.255.1"           # jobs at once, each with a network; where they ask for names (setup.sh)
BACK_MAX, DISK_MIN, FILES_MIN = 1 << 30, 2 << 30, 50_000        # bytes a job may bring back; bytes and files free on the disk for a job to start
# What a job may leave in the copy for the next one. All else that is not in the project is swept away before each job.
KEPT = ("node_modules", ".venv", "venv", "target", ".next", ".cache", ".turbo", ".gradle", ".tox", ".nox")
# And in its home folder: where tools keep what they fetched. All else there, settings and programs, goes before each job.
# (What stands in SETTINGS lies inside a cache and goes too.)
SETTINGS = (".cargo/config.toml", ".cargo/config", ".gradle/init.d", ".gradle/init.gradle", ".gradle/init.gradle.kts",
            ".gradle/gradle.properties", ".m2/settings.xml", ".m2/settings-security.xml", ".nuget/NuGet", "go/env")
CACHES = (".cache", ".npm", ".cargo", ".rustup", ".gradle", ".m2", "go", ".bun", ".deno", ".nuget", ".local/share/mise",
          ".local/share/uv/python", ".local/share/pnpm")
HEAD_MAX, LIST_MAX, PIECE, SLOTS = 64 << 10, 64 << 20, 64 << 10, 16
NOT_NOW, LOST, OWN, OVER_TIME, OVER_MEMORY = 75, 76, 125, 124, 137
JAIL = ["DynamicUser=yes", "StateDirectoryMode=0700", "ProtectHome=yes", "PrivateDevices=yes", "ProtectProc=invisible",
        "ProtectKernelTunables=yes", "ProtectKernelModules=yes", "ProtectKernelLogs=yes", "ProtectControlGroups=yes",
        "ProtectClock=yes", "ProtectHostname=yes", "RestrictRealtime=yes", "LockPersonality=yes", "RestrictNamespaces=yes",
        "CapabilityBoundingSet=", "SystemCallArchitectures=native", "PrivateIPC=yes",
        "TemporaryFileSystem=/dev/shm:mode=1777", "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK", f"IPAddressAllow={NAMES}",
        f"BindReadOnlyPaths={HERE}/resolv.conf:/run/systemd/resolve/stub-resolv.conf", "InaccessiblePaths=-/mnt/lima-cidata",
        "TasksMax=4096", "LimitFSIZE=8G", "MemorySwapMax=512M", "TimeoutStopSec=5", "OOMPolicy=stop", "Nice=10"]


# ---------- frames ----------

def send(kind: str, data=b""):
    data = data if isinstance(data, (bytes, bytearray, memoryview)) else json.dumps(data).encode()
    buf = memoryview(kind.encode() + struct.pack(">I", len(data)) + bytes(data))
    while buf:
        buf = buf[os.write(1, buf):]


def exactly(n: int) -> bytes:
    out = bytearray()
    while len(out) < n:
        piece = os.read(0, min(n - len(out), 1 << 20))
        if not piece:
            raise EOFError("the connection closed")
        out += piece
    return bytes(out)


def frame(cap: int) -> tuple[str, bytes]:
    head = exactly(5)
    size = struct.unpack(">I", head[1:])[0]
    if size > cap:
        raise ValueError(f"a frame of {size} bytes, the limit here is {cap}")
    return chr(head[0]), exactly(size)


# ---------- root: does it fit, start the jail, make sure it ends ----------

def refuse(why: str, never=False):
    send("R", {"why": why, "never": never})
    sys.exit(NOT_NOW)


@contextlib.contextmanager
def admission():
    RUN.mkdir(mode=0o700, exist_ok=True)
    (RUN / "jobs").mkdir(mode=0o700, exist_ok=True)
    with open(RUN / "admit.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def held(path: Path) -> bool:
    """Whether a running program holds this file's lock (the kernel lets go when it dies, however it dies)."""
    try:
        with open(path) as f:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    except FileNotFoundError:
        return False


def ctl(*words) -> str:
    return subprocess.run(["systemctl", *words], capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout


def jobs() -> list[dict]:
    """The jobs running here (call it under `admission`). A job whose runner died is ended and forgotten."""
    live = {}
    for p in (RUN / "jobs").glob("*.json"):
        if held(p):
            with contextlib.suppress(OSError, ValueError):
                live[p.stem] = json.loads(p.read_text())
        else:
            p.unlink(missing_ok=True)
    for line in ctl("list-units", "--all", "--plain", "--no-legend", "workshed-job-*.service").splitlines():
        unit = line.split()[0]
        if unit.removeprefix("workshed-job-").removesuffix(".service") not in live:
            ctl("stop", unit)
            ctl("reset-failed", unit)
    return list(live.values())


def limits() -> tuple[int, int, int, float]:
    """-> MB and cores for the biggest job, MB and cores for all jobs together.
    Cores: a quarter more than there are, because jobs are counted by what they used before and rarely peak together.
    Memory: up to 1 GB more than there is, for the same reason; the swap file has room for all of it."""
    info = {k: int(v) >> 10 for k, v in re.findall(r"(\w+):\s+(\d+)", Path("/proc/meminfo").read_text())}
    mem, cpus = info["MemTotal"] - KEEP_MB, os.cpu_count()
    return mem, cpus, mem + min(info["SwapTotal"] // 2, 1024), cpus * 1.25


def shut() -> list[str]:
    """The addresses no job may open a connection to, in or out: private networks, the home network, the machine this box is on.
    The box's own firewall (setup.sh) says the same; this list is per job, as its unit's filter and as its routes."""
    return (HERE / "shut").read_text().split()


def network(n: int, make=True) -> str:
    """The n-th job's own network, new for each job: a localhost of its own (two jobs that both serve on port 3000 must not see
    each other's pages), names and the way out from this box, and an instant no to every address that is shut."""
    name, near = f"job{n}", f"10.213.{n}.1"
    for words in (f"link del {name}", f"netns del {name}"):     # also what a killed runner left
        subprocess.run(["ip", *words.split()], capture_output=True, stdin=subprocess.DEVNULL)

    def ip(where, *lines):
        subprocess.run(["ip", *where, "-batch", "-"], input="\n".join(lines) + "\n", text=True, check=True,
                       stdout=subprocess.DEVNULL)
    if make:
        ip([], f"addr replace {NAMES}/32 dev lo", f"netns add {name}", f"link add {name} type veth peer name eth0 netns {name}",
           f"addr add {near}/30 dev {name}", f"link set {name} up")
        ip(["-n", name], "link set lo up", f"addr add 10.213.{n}.2/30 dev eth0", "link set eth0 up",
           f"route add default via {near}", f"route add {NAMES} via {near}",
           *(f"route replace prohibit {x}" for x in shut() if ":" not in x))
        # An address that never answers is given up after about 7 s, not after 131: most names have several.
        subprocess.run(["ip", "netns", "exec", name, "sysctl", "-qw", "net.ipv4.tcp_syn_retries=2"], check=True,
                       stdin=subprocess.DEVNULL)
    return f"/run/netns/{name}"


def number(spec: dict, key: str, low, high):
    v = spec.get(key)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not low <= v <= high:
        refuse(f"{key} must be a number from {low} to {high}", never=True)
    return v


def version() -> str:
    """Of this file, of setup.sh and of what is installed. Your computer has the same three: when they differ, no job runs."""
    return hashlib.sha256(b"".join((HERE / f).read_bytes() for f in ("box.py", "setup.sh", "want.json"))).hexdigest()[:12]


def forget(slot: str):
    """A copy and all that was built in it, and the name systemd gave it. (rm, because no depth of folders stops it.)"""
    subprocess.run(["rm", "-rf", "--one-file-system", f"/var/lib/private/{STATE}/{slot}"], capture_output=True,
                   stdin=subprocess.DEVNULL)
    with contextlib.suppress(OSError):
        os.unlink(f"/var/lib/{STATE}/{slot}")
    (USED / slot).unlink(missing_ok=True)


def tidy(used: set):
    """Copies nobody used for OLD_S go, and when the disk fills up more of them, the longest unused first. Never one in use."""
    def full():
        d = os.statvfs("/")                 # a disk is also full when it can take no more files, however small
        return 100 * (1 - min(d.f_bavail / d.f_blocks, d.f_favail / (d.f_files or 1)))

    def last(p):                            # not the folder's own date: that is the job's to set
        with contextlib.suppress(OSError):
            return (USED / p.name).stat().st_mtime
        return 0
    tight = full() >= DISK_FULL
    for p in sorted(Path(f"/var/lib/private/{STATE}").glob("*-*"), key=last):
        if p.name not in used and (time.time() - last(p) > OLD_S or tight and full() >= DISK_OK):
            forget(p.name)


def packed() -> bool:
    d = os.statvfs("/")
    return d.f_bavail * d.f_frsize < DISK_MIN or d.f_files > 0 and d.f_favail < FILES_MIN


def run():
    try:
        kind, data = frame(HEAD_MAX)
    except EOFError:
        sys.exit(LOST)
    spec = json.loads(data) if kind == "H" else {}
    if spec.get("box") != version():
        refuse("its box was set up by another version, or with other [box] settings: workshed update (computers that share a box need the same)", never=True)
    jid, copy = str(spec.get("id", "")), str(spec.get("copy", ""))
    if not (re.fullmatch(r"[a-z0-9]{6,20}", jid) and re.fullmatch(r"[a-z0-9]{12}", copy)):
        refuse("the job's id or copy name is not a plain short name", never=True)
    cap, cpus, all_mem, all_cpu = limits()
    mem, cpu, seconds = number(spec, "mem", 64, cap), number(spec, "cpu", 0.1, cpus), number(spec, "max", 1, 604800)
    load = number(spec, "load", 0.01, cpu)
    unit = f"workshed-job-{jid}.service"
    with admission():
        if (RUN / "closing").exists():
            refuse("the box is switching itself off")
        now = jobs()
        if sum(j["mem"] for j in now) + mem > all_mem or round(sum(j["load"] for j in now) + load, 2) > all_cpu:
            refuse(f"no room: {len(now)} running, {all_mem - sum(j['mem'] for j in now)} of {all_mem} MB and "
                   f"{all_cpu - sum(j['load'] for j in now):.2g} of {all_cpu:g} cores free")
        slot = next((n for n in range(SLOTS) if f"{copy}-{n}" not in {j["slot"] for j in now}), None)
        net = next((n for n in range(NETS) if n not in {j["net"] for j in now}), None)
        if None in (slot, net) or (RUN / "jobs" / f"{jid}.json").exists():
            refuse("too many jobs of this project at once" if slot is None else "too many jobs at once" if net is None else
                   "this job is already here")
        slot = f"{copy}-{slot}"
        if spec.get("clean"):
            forget(slot)
        tidy({j["slot"] for j in now} | {slot})
        if packed():
            forget(slot)                    # what this project itself left there may be what fills it, and nobody uses it now
            if packed():
                refuse("its disk is nearly full")
        USED.mkdir(mode=0o700, exist_ok=True)
        (USED / slot).touch()
        note = open(RUN / "jobs" / f"{jid}.json", "w")
        fcntl.flock(note, fcntl.LOCK_EX)
        note.write(json.dumps({"id": jid, "slot": slot, "net": net, "mem": mem, "load": load, "since": int(time.time()),
                               "name": re.sub(r"[^\w .:/@+-]", "", str(spec.get("name", "")))[:60]}))
        note.flush()
    try:
        netns = network(net)
    except (OSError, subprocess.CalledProcessError) as e:
        refuse(f"it could not make a network for the job: {e}")
    home = f"/var/lib/{STATE}/{slot}/home"
    props = [*JAIL, f"IPAddressDeny={' '.join(shut())}", f"NetworkNamespacePath={netns}", f"User=ws{slot}",
             f"StateDirectory={STATE}/{slot}", f"MemoryMax={int(mem)}M", f"RuntimeMaxSec={int(seconds)}",
             f"CPUWeight={min(10000, max(1, int(cpu * 100)))}",       # its share when all cores are wanted
             # node by itself takes half of `mem` as its limit and gives up there (exit 134); near 3/4 it cleans up and goes on
             f"Environment=HOME={home} WORKSHED=1 WORKSHED_JOB={jid} CI=1 LANG=C.UTF-8 PYTHONUNBUFFERED=1 "
             f"PATH=/usr/local/bin:/usr/bin:/bin:{home}/.local/bin NODE_OPTIONS=--max-old-space-size={int(mem * 0.75)} "
             f"MISE_TRUSTED_CONFIG_PATHS=/ MISE_YES=1 COREPACK_ENABLE_DOWNLOAD_PROMPT=0"]
    argv = ["systemd-run", "--quiet", "--pipe", "--wait", "--service-type=exec", f"--unit={unit}",
            *[x for p in props for x in ("-p", p)], "--", "/usr/bin/python3", "-I", str(HERE / "box.py"), "inner"]
    ended, group = [], Path("/sys/fs/cgroup/system.slice") / unit
    for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(s, lambda *_: ended.append("told to stop"))
    proc = subprocess.Popen(argv, start_new_session=True)
    gone = select.poll()
    gone.register(1, 0)                     # nothing to read or write: only "the other side hung up"
    try:
        while proc.poll() is None and not ended:
            if any(ev & (select.POLLERR | select.POLLHUP) for _, ev in gone.poll(300)):
                ended.append("the connection closed")
            elif memory(group) > mem:       # MemoryMax does not count swap, and the promise to the other jobs does
                ended.append(OVER_MEMORY)
        if ended:
            ctl("stop", unit)
            proc.wait()
    finally:
        why = ctl("show", unit, "-p", "Result", "--value").strip()
        ctl("reset-failed", unit)
        network(net, make=False)
        (RUN / "jobs" / f"{jid}.json").unlink(missing_ok=True)
        (RUN / "busy").touch()
    if OVER_MEMORY in ended:
        sys.exit(OVER_MEMORY)
    sys.exit(LOST if ended or proc.returncode == LOST else {"timeout": OVER_TIME, "oom-kill": OVER_MEMORY}.get(why, 0))


def room():
    cap, cpus, all_mem, all_cpu = limits()
    try:
        days = int((time.time() - (HERE / "updated").stat().st_mtime) / 86400)
    except OSError:
        days = 999
    with admission():
        now = jobs()
    print(json.dumps({"mem_mb": all_mem - sum(j["mem"] for j in now), "mem": cap, "cpus": cpus, "all": [all_mem, all_cpu],
                      "cpu_free": round(all_cpu - sum(j["load"] for j in now), 2), "disk_free_gb": shutil.disk_usage("/").free >> 30,
                      "box": version(), "updates_days": days, "jobs": len(now)}))


def idle():
    if not SLEEPS.exists():                 # ends in a poweroff, and this file also lies on your own computer
        sys.exit("this machine never switches itself off (setup.sh marks the ones that do)")
    with admission():
        busy = RUN / "busy"
        if jobs() or not busy.exists():
            return busy.touch()
        if time.time() - busy.stat().st_mtime < IDLE_S:
            return None
        (RUN / "closing").touch()           # a job that arrives now is told to come back, and wakes the box again
    subprocess.run(["fstrim", "/"], capture_output=True)    # the machine gets the room of deleted copies back
    ctl("poweroff")
    return None


# ---------- inside the jail: no rights, sees only its own folder ----------

def place(src: Path, rel: str) -> Path:
    """Makes room for a file at src/rel: the folders below src become real folders, nothing is in its place."""
    path, *folders = src / rel, *reversed((src / rel).parents)
    for p in folders[len(src.parents) + 1:]:                # only what lies below src
        if p.is_symlink() or os.path.lexists(p) and not p.is_dir():
            p.unlink()
        p.mkdir(exist_ok=True)
    if path.is_dir() and not path.is_symlink():
        away(path)
    else:
        path.unlink(missing_ok=True)        # also a pipe, which would hold whoever opens it
    return path


def away(path: Path):
    """A folder and all in it. By rm, because no depth of folders stops it, and with full names, because PATH may lead to a program
    an earlier job left."""
    for words in (["/bin/chmod", "-R", "u+rwX"], ["/bin/rm", "-rf"]):
        subprocess.run([*words, "--", path], capture_output=True, stdin=subprocess.DEVNULL)
    if os.path.lexists(path):
        raise ValueError(f"{path.name[:200]} of an earlier job cannot be removed, --clean starts from nothing")


def sweep_home(home: Path, at=""):
    """All but CACHES goes: a setting or a program an earlier job left there would change what this one does."""
    (home / at).chmod(0o755)                # a job may have shut it
    for p in (home / at).iterdir():
        rel = f"{at}/{p.name}".lstrip("/")
        if p.is_symlink() or not p.is_dir():
            p.unlink()
        elif any(c.startswith(f"{rel}/") for c in CACHES):
            sweep_home(home, rel)
        elif rel not in CACHES:
            away(p)
    for p in (home / s for s in SETTINGS if not at):
        if p.is_dir() and not p.is_symlink():
            away(p)
        else:
            p.unlink(missing_ok=True)


def sweep(src: Path, files: dict):
    """Away with all that is not on the list, except KEPT folders: a file an earlier job made must not change this one's result."""
    def stuck(e):
        raise ValueError(f"{e.filename} of an earlier job cannot be read, --clean starts from nothing")
    folders = {str(up) for p in files for up in Path(p).parents}
    src.chmod(0o755)
    for at, subs, names in os.walk(src, onerror=stuck):
        for name in [*subs, *names]:
            path = Path(at, name)
            rel, real = str(path.relative_to(src)), path.is_dir() and not path.is_symlink()
            if rel in files and not real or real and (rel in folders or name in KEPT):       # a link in a folder's place goes
                if rel in folders:
                    path.chmod(0o755)       # a job may have shut it
                continue
            if real:                        # some tools make folders that not even their owner may write to (Go's modules)
                away(path)
            else:
                path.unlink()
        # a KEPT folder is left alone, unless the project itself has files in one that is called so
        subs[:] = [s for s in subs if Path(at, s).is_dir() and
                   (s not in KEPT or str(Path(at, s).relative_to(src)) in folders)]


def lies_there(path: Path, blob: str, kind: str, size: int) -> bool:
    """Whether this very file is there already. Read in full, because its date is what an earlier job says it is; but not when the
    size differs: a job can make a file of any size in no time, and reading that would hold up the next one."""
    try:
        if kind == "link":
            body = os.readlink(path).encode()
        else:
            with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
                st = os.fstat(f.fileno())
                if not stat.S_ISREG(st.st_mode) or st.st_size != size or st.st_nlink > 1 or bool(st.st_mode & 0o100) != (kind == "x"):
                    return False
                body = f.read()
    except OSError:
        return False
    return hashlib.sha1(b"blob %d\0" % len(body) + body).hexdigest() == blob


def write_copy(src: Path, files: dict):
    """Brings src to exactly the files on the list, and what is KEPT."""
    if any(p.startswith("/") or not p or set(p.split("/")) & {"", ".", ".."} for p in files):
        raise ValueError("a path in the list leaves the folder")
    if src.is_symlink() or not src.is_dir():
        src.unlink(missing_ok=True)
        src.mkdir()
    sweep(src, files)
    need = [p for p, (blob, kind, size) in files.items() if not lies_there(src / p, blob, kind, size)]
    send("N", need)
    wanted, out = set(need), None
    try:
        while (got := frame(4 << 20))[0] != "E":
            kind, data = got
            if kind == "F":
                if out:
                    out.close()
                    out = None
                head = json.loads(data)
                rel = head["path"]
                if rel not in wanted:
                    raise ValueError("a file arrived that is not on the list")
                wanted.discard(rel)
                path = place(src, rel)
                if files[rel][1] == "link":
                    os.symlink(head["link"], path)
                else:
                    out = open(path, "wb")
                    path.chmod(0o755 if files[rel][1] == "x" else 0o644)
            elif kind == "D" and out:
                out.write(data)
            else:
                raise ValueError("the files arrived in a way that makes no sense")
    finally:
        if out:
            out.close()
    if wanted:
        raise ValueError(f"{len(wanted)} files of the list did not arrive")


def results(top: Path, wanted: list, began: float) -> dict:
    """Sends the asked-for files, each once. -> how many went, how many of them this run did not touch, how many links stayed (a
    link means nothing over there), and which files could not be read."""
    names, missed, got, old, links, size = set(), [], 0, 0, 0, 0

    def lost(e):
        missed.append(f"{os.path.relpath(e.filename, top)} ({e.strerror})")
    for m in {m for w in wanted for m in glob.glob(w, root_dir=top, recursive=True, include_hidden=True)}:
        names.add(os.path.normpath(m))
        if (top / m).is_dir() and not (top / os.path.normpath(m)).is_symlink():
            for folder, subs, below in os.walk(top / m, onerror=lost):
                names.update(os.path.relpath(os.path.join(folder, x), top) for x in (*below, *subs))
    size = sum(os.lstat(top / m).st_size for m in names if os.path.isfile(top / m))
    if size > BACK_MAX:                     # said before a byte of it takes up somebody's line
        raise ValueError(f"{size >> 20} MB, the limit is {BACK_MAX >> 20}")
    for m in sorted(names - {"."}):
        path = top / m
        if path.is_symlink():
            links += 1
        elif path.is_file():
            try:
                with open(path, "rb") as f:
                    st = os.fstat(f.fileno())
                    send("F", {"path": m, "x": bool(st.st_mode & 0o100)})
                    while piece := f.read(PIECE):
                        send("D", piece)
                got, old = got + 1, old + (st.st_ctime < began)
            except OSError as e:
                lost(e)
    return {"got": got, "old": old, "links": links, "missed": len(missed),
            "why": f"{len(missed)} files did not come back: {', '.join(missed[:3])}" if missed else ""}


def memory(group: Path) -> int:
    """What the job's programs hold right now, in MB, without the file cache (which only fills room nobody needs)."""
    with contextlib.suppress(OSError, KeyError):
        swap = int((group / "memory.swap.current").read_text())         # first: what moves between the two reads is missed, not doubled
        now = {k: int(v) for k, v in re.findall(r"^(\w+) (\d+)$", (group / "memory.stat").read_text(), re.M)}
        return now["anon"] + now["shmem"] - now["swapcached"] + swap >> 20
    return 0


def own_group() -> Path:
    """Where the kernel keeps count of this job: its memory, its processor time."""
    return Path("/sys/fs/cgroup" + Path("/proc/self/cgroup").read_text().strip().split("::")[-1])


def busy_seconds(group: Path) -> float:
    """The processor time the job's group has used so far."""
    with contextlib.suppress(OSError, TypeError):
        return int(re.search(r"^usage_usec (\d+)", (group / "cpu.stat").read_text(), re.M)[1]) / 1e6
    return 0


def idle_seconds() -> float:
    """How long the cores of this box had nothing to do since it started, all of them added up."""
    return float(Path("/proc/uptime").read_text().split()[1])


def cores_wanted(used: float, took: float, rested: float, counted: float) -> float:
    """The cores a job is remembered with: what it used on average. While the box had nearly no idle core it may have wanted more
    than it got: then no less than it was counted with. (Else all jobs of a full box look small, and ever more are let in.)"""
    got = used / max(took, 1)
    return round(max(got, counted) if rested < took * os.cpu_count() / 10 else got, 2)


def inner():
    if os.geteuid() == 0:                   # typed at the door, outside any jail
        sys.exit("only `run` starts this")
    with contextlib.suppress(OSError):      # a job that ends "every python3" must not hit its own runner
        Path("/proc/self/comm").write_text("workshed-runner")
    here = Path(os.environ["STATE_DIRECTORY"])
    group = own_group()
    src, home = here / "src", here / "home"
    try:
        if home.is_symlink() or not home.is_dir():
            home.unlink(missing_ok=True)
            home.mkdir()
        sweep_home(home)
        (home / ".local/bin").mkdir(parents=True, exist_ok=True)
        kind, data = frame(LIST_MAX)
        job = json.loads(data) if kind == "M" else {}
        write_copy(src, job["files"])
        cwd = (src / job.get("cwd", ".")).resolve()
        if not cwd.is_relative_to(src.resolve()):
            raise ValueError("the working folder leaves the copy")
        cwd.mkdir(parents=True, exist_ok=True)              # git knows no empty folders
        began = time.time() - 0.1           # a file's time is taken from a clock that may lag a little
        t0, rested, used, child = time.monotonic(), idle_seconds(), busy_seconds(group), subprocess.Popen(
            job["cmd"], cwd=cwd, env=os.environ | job.get("env", {}), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, start_new_session=True)
    except EOFError:
        sys.exit(LOST)
    except (OSError, ValueError, KeyError, TypeError) as e:
        send("X", {"exit": 127 if isinstance(e, FileNotFoundError) else OWN, "why": f"it did not start: {e}"[:400]})
        return
    sel, since, peak, look = selectors.DefaultSelector(), None, 0, 0
    sel.register(0, selectors.EVENT_READ, "lease")
    sel.register(child.stdout, selectors.EVENT_READ, "o")
    sel.register(child.stderr, selectors.EVENT_READ, "e")
    while len(sel.get_map()) > 1:
        for key, _ in sel.select(0.2):
            piece = os.read(key.fd, PIECE)
            if piece and key.data != "lease":
                send(key.data, piece)
            elif not piece and key.data == "lease":
                sys.exit(LOST)              # the lease ended; the jail's end kills whatever the job started
            elif not piece:
                sel.unregister(key.fileobj)
        now = time.monotonic()
        if now > look:
            peak, look = max(peak, memory(group)), now + 0.3
        if child.poll() is not None:        # it ended; a program it left behind may hold its output open: wait 1 s
            since = since or now
            if now - since > 1:
                break
    code, took, end, load = child.wait(), round(time.monotonic() - t0, 1), {"why": ""}, 0
    with contextlib.suppress(OSError):                  # now, before its files are sent and the cores rest
        load = cores_wanted(busy_seconds(group) - used, took, idle_seconds() - rested, job["load"])
    if job.get("get"):
        try:
            end = results(cwd, job["get"], began)
        except (OSError, ValueError) as e:
            end = {"got": 0, "missed": 1, "why": f"its files did not come back: {e}"}
    with contextlib.suppress(OSError, TypeError):
        if int(re.search(r"^oom_kill (\d+)", (group / "memory.events").read_text(), re.M)[1]):
            end["why"] = "a program in it ran out of memory. " + end["why"]
    send("X", {"exit": 128 - code if code < 0 else code, "seconds": took, "peak_mb": peak, "load": load,
               "arch": os.uname().machine} | end)


if __name__ == "__main__":
    verb = os.environ.get("SSH_ORIGINAL_COMMAND", " ".join(sys.argv[1:]))
    todo = {"run": run, "room": room, "idle": idle, "inner": inner}.get(verb)
    sys.exit(todo() if todo else "box.py: run | room | idle")
