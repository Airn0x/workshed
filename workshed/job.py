"""One try of one job on one machine: sends the copy, passes the output on, takes the files that come back."""
import contextlib
import fnmatch
import io
import json
import os
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from pathlib import Path

from . import queue
from .config import Stop, state
from .copy import open_inside
from .machines import Busy, pinned, say, to_box, wake
from .queue import MB, plain

NOT_NOW, LOST, OVER_TIME, OWN, OVER_MEMORY = 75, 76, 124, 125, 137
ANSWER_S, CONFIRM_S = 120, 10               # how long a box may take to say yes or no, and to confirm that a job is over
MAX_OUT, MAX_BACK, MAX_FRAME, MAX_BACK_FILES, MAX_DEEP = 200 * MB, 1100 * MB, 64 * MB, 50_000, 50
SHORT = "out of memory"                     # the words when the job, or a program in it, had too little
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
# What a job sends back never lands here under one of these names: git, your shell or a coding agent would obey it.
ORDERS = {"claude.md", "claude.local.md", "agents.md", "agents.override.md", "gemini.md", "copilot-instructions.md", ".claude", ".codex",
          ".gemini", ".cursor", ".cursorrules", ".windsurf", ".windsurfrules", ".clinerules", ".mcp.json", ".vscode", ".idea", ".git",
          ".gitconfig", ".gitmodules", ".envrc", "mise.toml", ".mise.toml", ".tool-versions", ".npmrc", ".yarnrc", ".yarnrc.yml",
          ".pnpmfile.cjs", ".bashrc", ".bash_profile", ".profile", ".zshrc", ".zshenv", ".zprofile", ".zlogin", ".bash_login",
          ".vimrc", ".exrc", ".nvim.lua", ".hg", ".github", ".husky", "mise.local.toml", ".mise", "opencode.json", ".opencode", ".agents", ".kiro",
          ".roo", ".aider.conf.yml", ".devcontainer", ".devcontainer.json", ".workshed.toml"}
HOLLOW = re.compile(r"(?<!\|)\|&?\s*(tail|head|tee|cat|grep|sed|awk|cut|sort|wc)\b")      # after one of these a red test ends as 0


class Lost(Exception):
    """The machine went away after the job had started there."""


class Unheard(KeyboardInterrupt):
    """Nobody reads our output any more (| head): the job ends like a cancelled one."""


def deaf():
    for s in SIGNALS:
        signal.signal(s, signal.SIG_IGN)


def mute(stream):
    """This stream leads nowhere any more: later writes, also Python's own at the end, must not fail on it."""
    os.dup2(os.open(os.devnull, os.O_WRONLY), stream.fileno())


def pour(stream, data: bytes):
    """Writes all of it. Whoever shares this pipe with us (node does) may have set it to fail when it is full: then we wait."""
    fd, left = stream.fileno(), memoryview(data)
    while left:
        try:
            left = left[os.write(fd, left):]
        except BlockingIOError:
            select.select([], [fd], [])


def later(seconds: float, what) -> threading.Timer:
    t = threading.Timer(seconds, what)
    t.daemon = True
    t.start()
    return t


def send(proc, kind: str, data=b""):
    """Straight to the pipe: nothing is held back that a later close would still have to write on a dead line."""
    data = data if isinstance(data, bytes) else json.dumps(data).encode()
    buf = memoryview(kind.encode() + struct.pack(">I", len(data)) + data)
    while buf:
        buf = buf[os.write(proc.stdin.fileno(), buf):]


def frames(pipe):
    while len(head := pipe.read(5)) == 5:
        size = struct.unpack(">I", head[1:])[0]
        if size > MAX_FRAME:
            raise Stop("the machine's answer made no sense")
        body = pipe.read(size)
        if len(body) < size:                # cut off in the middle; how it ended, the exit code says
            return
        yield chr(head[0]), body


def asked_for(name: list, wanted: list) -> bool:
    """Whether a path, or a folder above it, matches a --get pattern, both cut at the slashes. (** is any number of folders.)"""
    if not wanted:
        return True
    if wanted[0] == "**":
        return any(asked_for(name[i:], wanted[1:]) for i in range(len(name) + 1))
    return bool(name) and fnmatch.fnmatchcase(name[0], wanted[0]) and asked_for(name[1:], wanted[1:])


def alike(name: str) -> str:
    """A name as a disk may take it that knows no capitals and no two ways to write a letter (a Mac's)."""
    return unicodedata.normalize("NFKC", "".join(c for c in name if unicodedata.category(c) != "Cf")).casefold()


class Tail(threading.Thread):
    """Reads a pipe to its end and keeps the last piece of it: however much comes, it fills nothing here."""
    def __init__(self, pipe):
        super().__init__(daemon=True)
        self.pipe, self.kept = pipe, b""
        self.start()

    def run(self):
        with contextlib.suppress(OSError, ValueError):
            while piece := os.read(self.pipe.fileno(), 64 << 10):
                self.kept = (self.kept + piece)[-16_000:]

    def text(self) -> str:
        self.join(2)
        return self.kept.decode(errors="replace").strip()


class Back:
    """The files that come back. They are the work of a program from outside: only what was asked for is taken, never a link, never
    a name something here would obey. They lie beside the --into folder until the job has ended, then become it at once."""
    def __init__(self, into: str, get: list):
        self.into, self.wanted = Path(into), [[x for x in os.path.normpath(g).split("/") if x != "."] for g in get]
        self.files, self.folders, self.size, self.out, self.bad = 0, set(), 0, None, None
        self.beside = Path(tempfile.mkdtemp(prefix=".workshed-", dir=self.into.parent))
        self.top = os.open(self.beside, os.O_RDONLY | os.O_DIRECTORY)

    def begins(self, head: dict):
        self.closed()
        rel = str(head.get("path"))
        name = rel.split("/")
        self.files += 1
        if self.bad:
            return
        if len(rel) < 4096:
            self.folders.update("/".join(name[:n]) for n in range(1, min(len(name), MAX_DEEP)))
        if self.files > MAX_BACK_FILES:
            self.bad = f"over {MAX_BACK_FILES:,} files came back"
        elif not any(asked_for(name, w) for w in self.wanted):
            self.bad = "it holds a file nobody asked for"
        elif len(rel) >= 4096 or len(name) > MAX_DEEP or len(self.folders) > MAX_BACK_FILES:
            self.bad = "it holds too many folders"
        elif bad := ORDERS & {alike(x) for x in name} or {"head"} & {alike(name[-1])}:          # HEAD makes any folder a git project
            self.bad = f"it holds {min(bad)}, which git, a shell or a coding agent here would obey"
        else:
            try:
                self.out = os.fdopen(open_inside(self.top, rel, os.O_WRONLY | os.O_CREAT | os.O_EXCL, make=True), "wb")
                os.fchmod(self.out.fileno(), 0o755 if head.get("x") else 0o644)
            except (OSError, ValueError) as e:
                self.bad = f"{plain(rel, 80)}: {getattr(e, 'strerror', None) or e}"

    def piece(self, data: bytes):
        self.size += len(data)
        if self.size > MAX_BACK:
            self.bad = f"over {MAX_BACK // MB} MB came back"
        elif self.out and not self.bad:
            try:
                self.out.write(data)
            except OSError as e:
                self.bad = str(e.strerror)

    def closed(self):
        if self.out:
            try:
                self.out.close()
            except OSError as e:
                self.bad = str(e.strerror)
            self.out = None

    def take(self):
        """All of it becomes the --into folder. -> what went wrong, or None."""
        self.closed()
        if not self.bad:
            try:
                os.chmod(self.beside, 0o755)
                os.rename(self.beside, self.into)           # works on a folder that is not there or empty, on nothing else
            except OSError as e:
                self.bad = f"{self.into}: {e.strerror}"
        return self.bad

    def drop(self):
        self.closed()
        os.close(self.top)
        shutil.rmtree(self.beside, ignore_errors=True)


def attempt(m: dict, job: dict, note) -> dict:
    """Runs the job on m. -> how it ended. Busy = nothing ran there. Lost = it went away after the start.
    What the job prints, brings back and says about its own end comes from the job's side and is believed only as that."""
    back = Back(job["into"], job["get"]) if job["get"] else None
    try:
        return talk(m, job, note, back)
    finally:
        if back:
            back.drop()


def give(proc, job: dict, need: list) -> int:
    """Sends the files the box does not have yet. -> how many bytes."""
    sent = 0
    for p in need:
        data, link = job["data"][p], job["files"][p][1] == "link"
        send(proc, "F", {"path": p, "link": data.decode()} if link else {"path": p})
        for at in range(0, 0 if link else len(data), MB):
            send(proc, "D", data[at:at + MB])
        sent += len(data)
    return sent


def talk(m: dict, job: dict, note, back) -> dict:
    proc = subprocess.Popen(to_box(m, "run"), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
                            start_new_session=True)                 # its own group: Ctrl-C is ours to pass on
    errors = Tail(proc.stderr)
    answers = io.BufferedReader(proc.stdout, MB)                    # named: when it is forgotten it closes the pipe
    end, started, printed, whole_line, heap, silent = None, None, 0, True, False, later(ANSWER_S, proc.kill)
    try:
        with contextlib.suppress(BrokenPipeError):                  # it hung up on us: why, its answer says
            send(proc, "H", {k: job[k] for k in ("id", "copy", "name", "mem", "cpu", "load", "max", "clean", "box")})
            send(proc, "M", {k: job[k] for k in ("files", "cmd", "env", "cwd", "get", "load")})
        for kind, body in frames(answers):
            silent.cancel()
            if kind == "R" and not started:
                no = json.loads(body)
                raise Busy(plain(no["why"]), never=bool(no.get("never")))
            if kind == "N" and not started:
                need = [p for p in dict.fromkeys(json.loads(body)) if p in job["files"]]
                with contextlib.suppress(BrokenPipeError):
                    sent = give(proc, job, need)
                    started = time.monotonic()                      # from here on the command may have begun
                    send(proc, "E")
                    note(state="running", machine=m["name"], started=started, mem=job["mem"])
                    say(f"{job['id']} runs on {m['name']} ({len(need)} of {len(job['files'])} files sent, {sent >> 10} KB)")
            elif kind in ("o", "e") and body:
                stream, left = sys.stdout if kind == "o" else sys.stderr, MAX_OUT - printed
                printed, whole_line = printed + len(body), body.endswith(b"\n")
                heap = heap or b"heap out of memory" in body and b"FATAL ERROR: " in body
                if left > 0:
                    try:
                        pour(stream, body[:left])
                    except OSError:
                        mute(stream)
                        raise Unheard from None
                    if printed >= MAX_OUT:
                        say(f"it printed over {MAX_OUT // MB} MB: the rest is dropped here, the job goes on")
            elif kind == "F" and back:
                back.begins(json.loads(body))
            elif kind == "D" and back:
                back.piece(body)
            elif kind == "X":
                x = json.loads(body)
                end = {k: x[k] for k in ("exit", "seconds", "peak_mb", "load", "got", "old", "links", "missed")
                       if type(x.get(k)) in (int, float)}
                end |= {"exit": int(end["exit"]) & 255, "why": plain(x.get("why", "")), "arch": plain(x.get("arch", ""), 20)}
                if end["exit"] == 134 or heap and end["exit"]:      # node stops at 3/4 of the job's memory (box.py)
                    end["why"] = f"node ran {SHORT} (or the program aborted). {end['why']}".strip()
    except KeyboardInterrupt as e:
        deaf()
        note(state="cancelling")
        proc.stdin.close()                  # the lease ends: the box ends the job and everything it started
        killer = later(CONFIRM_S, proc.kill)
        while os.read(proc.stdout.fileno(), MB):
            pass
        sure = proc.wait() in (LOST, 0)
        killer.cancel()
        return {"exit": 141 if isinstance(e, Unheard) else 130, "open": not whole_line,
                "why": ("nobody reads its output any more" if isinstance(e, Unheard) else "cancelled") + "; the machine " +
                ("says everything it started was ended" if sure else "did not confirm (it ends the job itself when the line drops)")}
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Stop("the machine's answer made no sense") from None
    finally:
        silent.cancel()
        with contextlib.suppress(OSError):
            proc.stdin.close()
        try:
            proc.wait(CONFIRM_S)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    said = errors.text() or "no answer"
    code, word = proc.returncode, plain(said.splitlines()[-1])
    if end is None:
        if not started:                     # asleep, off or broken
            pinned(m, said)
            raise Busy(word, away=True)
        if code in (255, LOST):             # ssh lost the line; or the box was told to stop
            raise Lost(word if code == 255 else "it was switched off")
        why = {OVER_TIME: f"stopped after {job['max']} s, its limit (bringing files back counts too)",
               OVER_MEMORY: f"{SHORT} (it had {job['mem']} MB)"}
        return {"exit": code if code in why else OWN, "seconds": round(time.monotonic() - started, 1), "open": not whole_line,
                "why": why.get(code) or f"it was cut off and its end is not known (did it end all programs of its user?) {word}"}
    end["open"] = not whole_line
    if back and end.get("got") and (bad := back.take()):
        end |= {"got": 0, "missed": 1, "why": f"no file was taken from the job: {bad}"}
    if back and end.get("got") == 0 and not end.get("missed"):
        end |= {"missed": 1, "why": f"{'only links' if end.get('links') else 'nothing'} matched --get {' '.join(job['get'])}. {end['why']}".strip()}
    if end.get("missed") and end["exit"] == 0:
        end["exit"] = OWN                   # the command was fine, but what was asked for is not here
    return end


def awake(m: dict, job: dict, note) -> dict:
    """attempt(), and once more after waking the box when it is asleep, on its way down or not there."""
    try:
        return attempt(m, job, note)
    except Busy as e:
        if not (e.away or "switching itself off" in str(e)):
            raise
    wake(m)
    return attempt(m, job, note)


class Place:
    """This job in the folder all jobs of this computer look at (queue.py)."""
    def __init__(self, job: dict):
        self.state = job
        self.path = state("run", f"job-{job['id']}.json")
        new = state("run", f"new-{job['id']}")
        self.lock = open(new, "w")
        queue.lock(self.lock)
        self.note()
        os.rename(new, self.path)           # only now, locked and filled, do the others see it

    def note(self, **more):
        self.state.update(more)
        # in one go, others read it meanwhile; also a sign of life for those who wait behind
        text = json.dumps(self.state).ljust(8192).encode()
        os.pwrite(self.lock.fileno(), text, 0)
        os.ftruncate(self.lock.fileno(), len(text))

    def leave(self):
        self.path.unlink(missing_ok=True)
        self.lock.close()
