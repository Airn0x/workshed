"""Run tests and builds on your spare machine, in a box that is shut off from your home network."""
import argparse
import contextlib
import hashlib
import json
import os
import platform
import resource
import secrets
import shlex
import signal
import subprocess
import sys
import time
import traceback
from pathlib import Path

from . import __version__, machines, queue, rules
from .config import HOST, MACHINE, NAME, Stop, add_machine, config_file, drop_machine, load, state
from .copy import FIRM, IGNORED, copy_of, home_of, open_inside, project, shown, summary
from .job import HOLLOW, LOST, NOT_NOW, OWN, SHORT, SIGNALS, Lost, Place, awake, deaf
from .machines import Busy, say
from .queue import FIRST, plain

TRIES, GIVE_UP_S = 3, 60                    # starts of one job at most; how long no machine at all may be there
# Programs that tell their makers how they are used are told not to. `--env` can say otherwise.
QUIET = dict.fromkeys(("DO_NOT_TRACK", "NEXT_TELEMETRY_DISABLED", "ASTRO_TELEMETRY_DISABLED", "TURBO_TELEMETRY_DISABLED"), "1")
HELP = """\
  workshed add mini me@192.168.1.20         a machine joins (it shows a plan and asks first)
  workshed run -- npm test                  run it there, on a clean copy of this project; output and exit code come back
  workshed run --get dist -- npm run build  and bring files back

  workshed ps                what runs and what waits        workshed cancel <id>|all     end it (Ctrl-C does the same)
  workshed machines          what is free where              workshed check [machine]     prove that a job cannot reach your network
  workshed off <machine>     no jobs there until `on`        workshed update [machine]    after a new version or new settings
  workshed remove <machine>  delete its box

Exit codes of run: the command's own, or 75 it never ran (no room in time, or no machine there), 76 the machine went away,
124 over --max, 125 workshed itself could not do it, 130 cancelled, 137 out of memory. The last line says which.
Settings: ~/.config/workshed/config.toml"""


# ---------- run ----------

def no_keys(texts: list, env: dict):
    """The command and the --env values go into the box: refused when a key or password is written out in one of them."""
    quoted = (f'{k}="{v}"' for k, v in env.items() if '"' not in v)              # as a whole, whatever signs are in it
    for text in (*texts, *(f"{k}={v}" for k, v in env.items()), *quoted):
        raw = text.encode(errors="replace")
        if shape := rules.shaped_like_a_key(raw):
            raise Stop(f"the command or an --env value holds something shaped like {shape}: keys stay here")
        if word := rules.written(raw, code=False):
            raise Stop(f"a password or token is written out in the command or an --env value ({word}): keys stay here. "
                       "A made-up one must say so, as in DB_PASSWORD=made-up-1")


def into_folder(a, job: str) -> str:
    """Where files that come back go: --into, new or empty, else a new folder in workshed-out, which git ignores."""
    if not a.into:
        out = Path("workshed-out")
        if out.is_symlink() or (out / ".gitignore").is_symlink():
            raise Stop("workshed-out, or .gitignore in it, is a link: files would land where it leads. Take it away, or use --into")
        out.mkdir(exist_ok=True)
        folder = os.open(out, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with contextlib.suppress(FileExistsError):
                file = open_inside(folder, ".gitignore", os.O_WRONLY | os.O_CREAT | os.O_EXCL)
                os.write(file, b"*\n")
                os.close(file)
        finally:
            os.close(folder)
        return str(out / job)
    into = Path(a.into)
    if into.is_symlink() or into.exists() and (not into.is_dir() or any(into.iterdir())):
        raise Stop(f"--into {a.into} is not a new or empty folder: old and new files would be mixed there")
    into.parent.mkdir(parents=True, exist_ok=True)
    return str(into)


def dry(a, top, part, cfg) -> int:
    files, data, stays, passed = copy_of(top, part, cfg["copy"]["max_mb"], cfg["copy"]["never"], a.allow)
    rows = [*files, *(f"# goes, it is allowed to: {p}" for p in passed), *(f"# stays: {p}: {why}" for p, why in stays)]
    print("\n".join(map(shown, rows)), flush=True)
    say(f"{len(files)} files, {data.total() >> 10} KB would be sent; nothing ran")
    return 0


def usable(a, cfg) -> list:
    """The machines this job may go to, or a plain reason why there is none."""
    if a.on:
        machines.named(cfg, a.on)
    every = [m for m in machines.ready(cfg) if a.on in (None, m["name"])]
    if not every:
        raise Stop("no machine is set up yet: workshed add <name> <user@address>" if not cfg["machines"] else
                   f"no machine is set up: workshed add {a.on or next(iter(cfg['machines']))}", NOT_NOW)
    if all(queue.off(m["name"]) for m in every):
        raise Stop("nothing ran: " + "; ".join(f"{m['name']} is off ({queue.off(m['name'])})" for m in every), NOT_NOW)
    return every


def run(a, cfg) -> int:
    try:
        folder = Path(a.dir).resolve(strict=True)
    except OSError as e:
        raise Stop(f"the folder {a.dir} is not there ({e.strerror})") from None
    top = project(folder, cfg["copy"]["never"])
    here = str(folder.relative_to(top))
    part, env = here if a.only else ".", QUIET | dict(e.split("=", 1) for e in a.env)
    a.allow = [os.path.normpath(os.path.join(here, x)) for x in a.allow]             # as it is typed: from this folder
    no_keys([*a.cmd, a.name or ""], env)
    if a.dry:
        return dry(a, top, part, cfg)
    every = usable(a, cfg)
    if os.path.basename(a.cmd[0]) in ("bash", "sh") and "pipefail" not in " ".join(a.cmd) and any(map(HOLLOW.search, a.cmd[1:])):
        say("careful: after a pipe the exit code is the last program's, a red test before `| tail` ends as 0. "
            "Begin with `set -o pipefail;` (bash), or cut the output here: workshed run ... 2>&1 | tail")
    files, data, stays, passed = copy_of(top, part, cfg["copy"]["max_mb"], cfg["copy"]["never"], a.allow)
    if held := [s for s in stays if s[1] != IGNORED]:
        say(f"{len(held)} files stay here: {summary(held)}")
    if passed:                              # the project itself may say so: then you should know
        say(f"{len(passed)} files go although a rule holds such ones back: {', '.join(map(shown, passed[:5]))}" + (" ..." if passed[5:] else ""))
    if sys.platform == "linux":             # from here on this program reads what a job sends back: that must not eat this computer
        resource.setrlimit(resource.RLIMIT_AS, (1 << 30, resource.getrlimit(resource.RLIMIT_AS)[1]))
    home = home_of(top)                     # a git worktree learns from its repository
    name, called = plain(os.path.basename(home) or top.name, 60), plain(a.name or os.path.basename(a.cmd[0]), 60)
    what = hashlib.sha256(json.dumps([home, here, a.cmd]).encode()).hexdigest()[:12]
    cpu = min(a.cpu, max(m["cpus"] for m in every))
    known, load = queue.usual(what, called, name, cpu)
    jid = secrets.token_hex(4)
    job = {"id": jid, "copy": hashlib.sha256(f"{platform.node()}\0{top}\0{part}".encode()).hexdigest()[:12], "name": called,
           "mem": a.mem or known or FIRST, "cpu": cpu, "load": load, "max": a.max, "clean": a.clean,
           "box": machines.version(cfg["box"]), "files": files, "data": data, "cmd": a.cmd, "env": env, "cwd": here, "get": a.get,
           "into": into_folder(a, jid) if a.get else None}
    place = Place({"id": jid, "pid": os.getpid(), "name": called, "project": name, "mem": job["mem"], "cpu": cpu, "load": load,
                   "max": a.max, "asked": time.monotonic(), "state": "waiting", "machine": None, "can": [m["name"] for m in every]})
    since = place.state["asked"]
    try:
        end, since = through(a, job, place, every)
    except KeyboardInterrupt:
        end = {"exit": 130, "why": "cancelled" if place.state.get("started") else "cancelled before it started"}
    except Stop as e:
        end = {"exit": e.code, "why": str(e)}
    except Exception as e:                  # a fault of ours: say it, and still leave a line in the history
        traceback.print_exc()
        end = {"exit": OWN, "why": f"workshed itself failed ({type(e).__name__})"}
    finally:
        place.leave()
    report(a, job, end, stays, round((place.state.get("started") or time.monotonic()) - since, 1))
    queue.remember({"ts": int(time.time()), "id": jid, "name": called, "project": name, "what": what, "machine": place.state["machine"],
                    "mem": job["mem"], "cpu": cpu, "exit": end["exit"], "seconds": end.get("seconds"), "load": end.get("load"),
                    # what ended for lack of memory teaches nothing: it may be a bug that ate all there was
                    "peak_mb": None if end["exit"] and SHORT in end.get("why", "") else end.get("peak_mb")})
    return end["exit"]


def through(a, job: dict, place: Place, every: list) -> tuple:
    """Waits for room, starts the job, and starts it again when its machine went away or it got too little memory by our own guess.
    -> (how it ended, since when it waited for its last start)."""
    def told(*_):                           # once: after that nothing interrupts the clean end
        deaf()
        raise KeyboardInterrupt
    for s in SIGNALS:
        if signal.getsignal(s) != signal.SIG_IGN:           # nohup means it
            signal.signal(s, told)
    want, load, since, why, told_why, noes, again, lonely, short, tries = job["mem"], job["load"], place.state["asked"], {}, None, 0, {}, None, None, 0
    while True:
        end, now, everyone, free = None, time.monotonic(), queue.jobs(), []
        gone = {m["name"]: queue.off(m["name"]) or queue.away(m["name"]) for m in every}
        there = [m for m in every if not gone[m["name"]]]
        why |= {n: reason for n, reason in gone.items() if reason}
        # what it gets: what it wants, or all of the biggest machine that is there
        mem, biggest = min(want, most := max(m["mem"] for m in there or every)), most
        job["cpu"] = min(a.cpu, max(m["cpus"] for m in there or every))
        job["load"] = min(load, job["cpu"])
        place.note(mem=mem, cpu=job["cpu"], load=job["load"], can=[m["name"] for m in there if m["mem"] >= mem])
        for m in there:
            if m["mem"] < mem or m["cpus"] < job["cpu"]:
                why[m["name"]] = "too small for it"
            elif no := queue.no_place(m, place.state, everyone):
                why[m["name"]] = no
            elif now > again.get(m["name"], 0):
                others = queue.there(m, everyone)
                free.append((sum(max(j["mem"] / m["mem"], j["load"] / m["cpus"]) for j in others), m["name"], m))
        for *_, m in sorted(free, key=lambda f: f[:2]):                     # the emptiest first
            job["mem"] = mem
            try:
                end = awake(m, job, place.note)
            except Busy as e:
                why[m["name"]] = str(e)
                noes += 1
                again[m["name"]] = time.monotonic() + min(10, noes)         # each question costs a connection
                if e.away:
                    queue.found_away(m["name"], e)
                if e.never:
                    every.remove(m)
                    if not every:
                        raise Stop(f"{m['name']}: {e}") from None
                    say(f"{m['name']} does not take it: {e}")
                continue
            except Lost as e:
                tries += 1
                say(f"{m['name']} went away while the job ran ({e})")
                if a.once or tries >= TRIES:
                    return {"exit": LOST, "why": "the machine went away while it ran" + (f", {tries} times" if tries > 1 else "")}, since
                say("it runs again where there is room")
                since, why, lonely = time.monotonic(), {}, None
                place.note(state="waiting", machine=None, started=None)
            break
        if end:
            if not (end["exit"] and SHORT in end.get("why", "")) or a.once or a.mem or end.get("got") or mem >= biggest or tries + 1 >= TRIES:
                return end, since
            say(f"{mem} MB were too little, which was a guess: it runs again with more")
            tries, want, short, since, why, lonely = tries + 1, biggest, end, time.monotonic(), {}, None
            place.note(state="waiting", machine=None, started=None)
            continue
        now, names = time.monotonic(), "; ".join(f"{n}: {w}" for n, w in why.items())
        lonely = None if any(not (queue.off(m["name"]) or queue.away(m["name"])) for m in every) else lonely or now
        if now - since > a.wait or lonely and now - lonely > GIVE_UP_S:
            if short:
                return short | {"why": f"{short['why'].rstrip('. ')}, and there was no room to run it again with more"}, since
            return {"exit": LOST if tries else NOT_NOW,
                    "why": ("it was lost, and there was no room to run it again: " if tries else "nothing ran: ") + names}, since
        if names != told_why and now - since > 3:                           # a moment's wait is not news
            say(f"{job['id']} waits ({names})")
            place.note(why=names[:300])
            told_why = names
        # each looks at all others: the further back, the less often
        time.sleep(min(20, 1 + sum(queue.goes_first(j, place.state, now) for j in everyone) / 10))


def report(a, job: dict, end: dict, stays: list, waited: float):
    """The last line: how it ended, and what that may mean."""
    if sys.stderr.isatty():                 # an unfinished sign to the terminal in the job's output would swallow the last line
        print("\x18\x1b[0m", end="", file=sys.stderr)
    if end.get("open"):
        print(file=sys.stderr)              # its last line had no end
    line = f"{job['id']} ended with {end['exit']}" + (f" after {end['seconds']:g} s" if "seconds" in end else "") + \
        (f" (it started after {waited:.0f} s)" if waited > 5 else "") + \
        (f", used about {end['peak_mb']} of {job['mem']} MB" if end.get("peak_mb") else "")
    if end.get("got"):
        line += f"; {end['got']} files are in {job['into']}"
        if end.get("old"):
            line += f", {end['old']} OF THEM NOT MADE BY THIS RUN (they lay there from before; --clean makes all anew)"
        if sys.platform != "linux" or end["arch"] != platform.machine():
            line += f" (a compiled one is for Linux on {end['arch']})"
    if end.get("links"):
        line += f"; {end['links']} links stayed there"
    if end["exit"] not in (0, NOT_NOW, LOST, 130) and (held := [s for s in stays if not s[1].startswith(FIRM)]):
        first = shlex.quote(shown(os.path.relpath(held[0][0], job["cwd"])))
        say(f"red may only mean that a file stayed here: {summary(held)}. When one may go:  --allow {first}")
    say(line + (f": {end['why']}" if end.get("why") else ""))


# ---------- the machines ----------

def add(a, cfg):
    if not NAME.fullmatch(a.machine):
        raise Stop("the name of a machine is small letters, digits and - (20 at most), like `mini`")
    if a.host and not HOST.fullmatch(a.host):
        raise Stop("the address is what you would type after `ssh`: user@address, or a name from ~/.ssh/config")
    old = cfg["machines"].get(a.machine)
    if old and a.host and a.host != old["host"]:
        raise Stop(f"{a.machine} is {old['host']} in {config_file()}: take another name, or workshed remove it first")
    given = {k: v for k in ("cpus", "memory", "disk", "port") if (v := getattr(a, k)) is not None}
    if old and given:
        raise Stop(f"{a.machine} is known already: change its {' and '.join(given)} in {config_file()}, then workshed update {a.machine}")
    for k, v in given.items():
        try:
            MACHINE[k][1](v)
        except ValueError:
            raise Stop(f"--{k} should be {MACHINE[k][2]}") from None
    if not (old or a.host):
        raise Stop(f"what is its address?  workshed add {a.machine} user@address")
    usual = {"disk": 40, "port": 60022}
    m = old or {"name": a.machine, "host": a.host, "cpus": None, "memory": None, "on_battery": False} | usual
    m |= given
    say(f"looking at {m['host']}")

    def keep(m):
        if not old:
            add_machine(m["name"], {k: m[k] for k in ("host", "cpus", "memory", "disk", "port") if usual.get(k) != m[k]})
    machines.make(m, cfg["box"], machines.facts(m), a.yes, keep)
    say(f"{a.machine} is ready. In a project:  workshed run -- <your test command>      And once:  workshed check {a.machine}")


def update(a, cfg):
    names = [a.machine] if a.machine else [m["name"] for m in machines.ready(cfg)]
    if not names:
        raise Stop("no machine is set up yet: workshed add <name> <user@address>")
    for n in names:
        machines.update(machines.named(cfg, n), cfg["box"])
        say(f"{n} is up to date")


def remove(a, cfg):
    m = machines.named(cfg, a.machine)
    if queue.there(m, queue.jobs()):
        raise Stop(f"a job runs there: workshed cancel it, or workshed off {a.machine} and wait", 1)
    if not a.forget:
        try:
            machines.alone(m)
        except Stop as e:
            raise Stop(f"{e}\nIf the machine is gone for good:  workshed remove {a.machine} --forget", 1) from None
        if not (a.yes or machines.yes(f"Delete the box on {a.machine} ({m['host']})? It holds only copies. Other computers that use it lose it too.")):
            raise Stop("nothing was changed", 1)
        try:
            r = machines.on(m, machines.LIMA["delete"], timeout=180)
        except subprocess.TimeoutExpired:
            r = None
        if r is None or r.returncode:
            raise Stop(f"{a.machine} did not do it: {machines.words(r) if r else 'no answer'}\n"
                       f"If the machine is gone for good:  workshed remove {a.machine} --forget", 1)
    drop_machine(a.machine)
    machines.forget(a.machine)
    say(f"{a.machine} is out; " + ("its box, if there is one, is still there:  limactl delete --force workshed" if a.forget else
                                   "Lima itself is still installed there"))


def switch(a, cfg):
    m, mark = machines.named(cfg, a.machine), state("off", a.machine)
    if a.verb == "on":
        mark.unlink(missing_ok=True)
        state("run", f"away-{a.machine}").unlink(missing_ok=True)
        return say(f"{a.machine} gets jobs again")
    mark.write_text(" ".join(a.why) or "switched off")
    count = len(queue.there(m, queue.jobs()))
    if not a.now:
        return say(f"{a.machine} gets no new jobs until `workshed on {a.machine}`" + (
            f"; {count} still running there go on (--now ends them)" if count else ""))
    try:
        r = machines.on(m, machines.LIMA["stop"], timeout=90)
    except subprocess.TimeoutExpired:
        raise Stop(f"{a.machine} gets no new jobs, but it does not answer. A box without a job switches itself off", 1) from None
    if r.returncode:
        raise Stop(f"{a.machine} gets no new jobs, but its box could not be switched off: {machines.words(r)}", 1)
    return say(f"{a.machine} is off until `workshed on {a.machine}`" + (
        f". Its {count} jobs start again on another machine, if there is one" if count else ""))


def show(a, cfg):
    if not cfg["machines"]:
        raise Stop("no machine yet: workshed add <name> <user@address>", 1)
    ready, wide = {m["name"]: m for m in machines.ready(cfg)}, max(map(len, cfg["machines"]))
    for name in cfg["machines"]:
        if name not in ready:
            line = f"not set up yet: workshed add {name}"
        elif why := queue.off(name):
            line = f"no new jobs: {why}"
        else:
            try:
                r = machines.room(ready[name])
                line = (f"{r['jobs']} jobs, {r['mem_mb']} of {r['all'][0]} MB and {r['cpu_free']:g} of {r['all'][1]:g} cores free, "
                        f"disk {r['disk_free_gb']} GB free")
                if r["box"] != machines.version(cfg["box"]):
                    line += f"; it needs  workshed update {name}"
                elif r["updates_days"] > 30:
                    line += f"; Ubuntu's updates are {r['updates_days']} days old: workshed update {name}"
            except Busy as e:
                line = f"{e}; up to {ready[name]['mem']} MB for a job"
        print(f"{name:<{wide}}  {line}")


def check(a, cfg) -> int:
    from . import proof
    names = [machines.named(cfg, a.machine)["name"]] if a.machine else [m["name"] for m in machines.ready(cfg)]
    if not names:
        raise Stop("no machine is set up yet: workshed add <name> <user@address>")
    return max(proof.prove(n, cfg) for n in names)


# ---------- the jobs ----------

def ps(a, cfg):
    rows = queue.jobs()
    if a.json:
        keep = ("id", "project", "name", "machine", "state", "mem", "load")
        print(json.dumps([{k: j[k] for k in keep} | {"seconds": round(time.monotonic() - (j.get("started") or j["asked"]))} for j in rows]))
        return
    for j in rows:
        since = time.monotonic() - (j.get("started") or j["asked"])
        print(f"{j['id']}  {j['state']:<10} {j['machine'] or '-':<8} {queue.age(since):>7}  {j['mem']:>6} MB  {j['project']}: {j['name']}" +
              (f"  ({j['why']})" if j["state"] == "waiting" and j.get("why") else ""))
    print(f"{sum(j['state'] == 'running' for j in rows)} running, {sum(j['state'] == 'waiting' for j in rows)} waiting")


def cancel(a, cfg):
    chosen = [j for j in queue.jobs() if a.id in (j["id"], "all")]
    if not chosen:
        raise Stop("nothing runs or waits" if a.id == "all" else f"there is no job {a.id} (workshed ps shows them)", 1)

    def alive():
        return [j for j in chosen if queue.held(state("run", f"job-{j['id']}.json"))]
    for sig in (signal.SIGTERM, signal.SIGKILL):            # the open line is the lease, so even the second makes a clean end
        for j in alive():                                   # its lock is held, so this number is that job's program
            with contextlib.suppress(ProcessLookupError):
                os.kill(j["pid"], sig)
                os.kill(j["pid"], signal.SIGCONT)
        end = time.monotonic() + 20
        while alive() and time.monotonic() < end:
            time.sleep(0.1)
    if left := alive():
        raise Stop(f"told to stop and still there: {', '.join(j['id'] for j in left)}", 1)
    say(f"ended: {', '.join(j['id'] for j in chosen)}")


# ---------- the words ----------

def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="workshed", description=__doc__, epilog=HELP, usage="workshed <word> ...",
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"workshed {__version__}")
    sub = p.add_subparsers(dest="verb", required=True, metavar="<word>", help=argparse.SUPPRESS)
    r = sub.add_parser("run", usage="workshed run [options] -- <command ...>", description="Runs a command on a machine with room.")
    r.add_argument("--get", action="append", default=[], metavar="PATH", help="bring this file or folder back (may repeat, may hold * and **)")
    r.add_argument("--into", metavar="DIR", help="where to, a new or empty folder (else workshed-out/<job>)")
    r.add_argument("--only", action="store_true", help="send only this folder, not the whole git project around it")
    r.add_argument("--dry", action="store_true", help="show what would be sent and what stays, run nothing")
    r.add_argument("--allow", action="append", default=[], metavar="FILE", help="this file may go although a rule holds it back (may repeat)")
    r.add_argument("--env", action="append", default=[], metavar="K=V", help="set a variable (may repeat; never a real key)")
    r.add_argument("--on", metavar="MACHINE", help="this machine only")
    r.add_argument("--mem", type=int, metavar="MB", help="the most it may hold; left out, it is learned from earlier runs")
    r.add_argument("--cpu", type=float, default=2, metavar="N", help="its share when others want the cores too (2); more when they are free")
    r.add_argument("--max", type=int, default=3600, metavar="S", help="end it after so many seconds (3600)")
    r.add_argument("--wait", type=float, default=1800, metavar="S", help="how long it may wait for room (1800)")
    r.add_argument("--name", help="what `ps` calls it; jobs of one name learn from each other")
    r.add_argument("--clean", action="store_true", help="forget what earlier runs left (node_modules, .venv, target ...)")
    r.add_argument("--once", action="store_true", help="never start it a second time, also when the machine went away")
    r.add_argument("--dir", default=".", metavar="DIR", help="the folder to run in (this one)")
    s = sub.add_parser("add", description="A machine joins: it shows a plan, asks, then makes the box there.")
    s.add_argument("machine", help="a short name for it, like `mini`")
    s.add_argument("host", nargs="?", help="what you type after `ssh`: user@address, or a name from ~/.ssh/config")
    s.add_argument("--cpus", type=int, help="cores for its box (half of what it has)")
    s.add_argument("--memory", type=int, metavar="GB", help="memory for its box while a job runs (3/8 of what it has)")
    s.add_argument("--disk", type=int, metavar="GB", help="the most disk its box may fill (40)")
    s.add_argument("--port", type=int, help="the port of the box's door on the machine's own localhost (60022)")
    s.add_argument("--yes", action="store_true", help="do not ask")
    sub.add_parser("machines", description="What is free on each machine.")
    s = sub.add_parser("check", description="Runs a job that tries to get out of the box, and shows what it reached.")
    s.add_argument("machine", nargs="?")
    s = sub.add_parser("update", description="Puts this version and the current settings into the box.")
    s.add_argument("machine", nargs="?")
    s = sub.add_parser("remove", description="Deletes the box on a machine and takes the machine out of the settings.")
    s.add_argument("machine")
    s.add_argument("--yes", action="store_true", help="do not ask")
    s.add_argument("--forget", action="store_true", help="the machine is gone: only forget it here")
    s = sub.add_parser("off", description="No new jobs on this machine.")
    s.add_argument("machine")
    s.add_argument("why", nargs="*")
    s.add_argument("--now", action="store_true", help="end what runs there and switch its box off")
    sub.add_parser("on", description="The machine gets jobs again.").add_argument("machine")
    sub.add_parser("ps", description="What runs and what waits.").add_argument("--json", action="store_true")
    sub.add_parser("cancel", description="Ends a job and everything it started.").add_argument("id", help="its id, or `all`")
    return p


def act(argv: list) -> int:
    p = parser()
    cut = argv.index("--") if "--" in argv else len(argv)
    a = p.parse_args(argv[:cut])
    a.cmd = argv[cut + 1:]
    if a.verb == "run":
        if not a.cmd and not a.dry:
            p.error("what shall it run?  workshed run [options] -- <command ...>")
        if any(os.path.isabs(g) or ".." in g.split("/") for g in a.get):
            p.error("--get is a path below the folder the command runs in")
        if a.into and not a.get:
            p.error("--into needs --get: which files shall come back?")
        if any("=" not in e or e.startswith("=") for e in a.env):
            p.error("--env is NAME=value")
        if (a.mem or 64) < 64 or a.cpu < 0.1 or not 1 <= a.max <= 604800:
            p.error("--mem is at least 64 (MB), --cpu at least 0.1, --max 1 to 604800 (seconds)")
    elif a.cmd:
        p.error("only `run` takes a command after --")
    return {"run": run, "ps": ps, "cancel": cancel, "add": add, "machines": show, "check": check, "off": switch, "on": switch,
            "update": update, "remove": remove}[a.verb](a, load()) or 0


def main() -> int:
    def ended(*_):                          # a closed terminal ends this like Ctrl-C, with everything tidied up
        raise KeyboardInterrupt
    for s in (signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(s) != signal.SIG_IGN:
            signal.signal(s, ended)
    try:
        return act(sys.argv[1:])
    except Stop as e:                       # a name in it may be a stranger's: no signs that steer the terminal
        say("\n".join(map(shown, str(e).split("\n"))))
        return e.code
    except Busy as e:
        say(str(e))
        return NOT_NOW
    except KeyboardInterrupt:               # before run() had anything to clean up
        return 130
    except SystemExit as e:                 # argparse says 2 for a wrong option, which a job's own exit code may be too
        return OWN if e.code == 2 else e.code or 0
    except BrokenPipeError:                 # | head
        os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
        return 141
    except Exception as e:                  # never Python's own exit code 1: that would look like a red test
        traceback.print_exc()
        say(f"workshed itself failed ({type(e).__name__}). Please report it with the lines above")
        return OWN


if __name__ == "__main__":
    sys.exit(main())
