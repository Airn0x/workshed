"""Who may start now. There is no server: every waiting `workshed run` looks at the same folder and decides by the same rules.

One file per living job of this computer, locked by its program as long as it lives. When a program dies, however it dies, the
kernel lets go of the lock and the others see that it is gone. The box has the last word (box.py, run()): another computer may
send jobs to it too.
"""
import contextlib
import fcntl
import json
import os
import re
import time
from pathlib import Path

from .config import state

MB = 1 << 20
FIRST = 1500                                # MB for a command nobody ran before
PATIENCE_S, AWAY_S = 300, 60
STILL_S = 400                               # a waiting job that has not moved for this long is frozen (Ctrl-Z): not waited for
GONE_S = 120                                # past --max by this much a job is over there


def off(name: str) -> str | None:
    """Why this machine gets no new jobs, when `workshed off` said so."""
    with contextlib.suppress(OSError):
        return state("off", name).read_text().strip() or "switched off"
    return None


def away(name: str) -> str | None:
    """Somebody found this machine away less than a minute ago: the others need not find out for themselves."""
    mark = state("run", f"away-{name}")
    with contextlib.suppress(OSError):
        return mark.read_text() if time.time() - mark.stat().st_mtime < AWAY_S else None
    return None


def found_away(name: str, why, longer=0):
    """Leaves the mark that away() reads, for AWAY_S (and `longer` seconds). One that still counts stays as it is."""
    if longer or not away(name):
        mark = state("run", f"away-{name}")
        mark.write_text(str(why))
        os.utime(mark, (time.time() + longer,) * 2)


def lock(file):
    """Holds this open file's lock until it is closed or the program ends, however it ends."""
    fcntl.flock(file, fcntl.LOCK_EX)


def held(path: Path) -> bool:
    try:
        with open(path) as f:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    except FileNotFoundError:
        return False


def jobs() -> list[dict]:
    """Every living job of this computer, oldest first. What programs that are gone left lying is taken away."""
    out = []
    for p in state("run", "x").parent.glob("job-*.json"):
        if not held(p):
            p.unlink(missing_ok=True)
            continue
        with contextlib.suppress(OSError, ValueError):
            out.append(json.loads(p.read_text()) | {"still": time.time() - p.stat().st_mtime})
    return sorted(out, key=lambda j: (j["asked"], j["id"]))


def there(m: dict, everyone: list) -> list[dict]:
    """The jobs that hold room on m. One that is past its --max was ended there long ago, even when its program here has not
    noticed (it stands still: Ctrl-Z, | less)."""
    return [j for j in everyone if j["machine"] == m["name"] and time.monotonic() - j["started"] < j["max"] + GONE_S]


def fit(m: dict, together: list) -> bool:
    mem, cpu = m["all"]
    return sum(j["mem"] for j in together) <= mem and round(sum(j["load"] for j in together), 2) <= cpu


def goes_first(j: dict, me: dict, now: float) -> bool:
    """Whether the waiting job j comes before mine. An older one does; but while it is the bigger one, a smaller job may use the
    room it cannot use, for PATIENCE_S at most."""
    return j["state"] == "waiting" and j["still"] < STILL_S and (j["asked"], j["id"]) < (me["asked"], me["id"]) and \
        (j["mem"] <= me["mem"] and j["load"] <= me["load"] or now - j["asked"] > PATIENCE_S)


def no_place(m: dict, me: dict, everyone: list) -> str | None:
    """Why `me` cannot start on m right now, or None when it can."""
    here, now = there(m, everyone), time.monotonic()
    if not fit(m, [*here, me]):
        return f"no room, {len(here)} running"
    first = [j for j in everyone if goes_first(j, me, now) and m["name"] in j["can"]]
    return None if fit(m, [*here, *first, me]) else "others wait for it first"


def usual(what: str, name: str, project: str, cpu: float) -> tuple[int, float]:
    """-> what a command that came without --mem gets, in MB (0: nobody knows), and the cores it is counted with (`cpu` at most).
    Both by its last five green runs and its last five of all: a quarter more memory than the most it held, and the most cores it
    used. One that never ended green may have ended early, so it gets at least what jobs like it (of that name, else of that
    project) needed. Too little memory is no harm: run() sees it and starts again with more."""
    green, mine, kin = [], [], []
    with contextlib.suppress(OSError), open(state("history.jsonl"), "rb") as f:
        f.seek(max(0, os.fstat(f.fileno()).st_size - 2 * MB))
        for line in f:
            with contextlib.suppress(ValueError, KeyError, TypeError):      # a line cut short, or a number a job made up
                r = json.loads(line)
                if 0 < r["peak_mb"] < 1_000_000 and 0 <= (r.get("load") or 0) < 1000:
                    kin += [r] * (r["project"] == project)
                    if r["what"] == what:
                        mine.append(r)
                        green += [r] * (r["exit"] == 0)
    same = [r for r in kin if r["name"] == name]
    kin = (same if len(same) > 1 else kin)[-10:]
    own, like = max([0, *(r["peak_mb"] for r in mine[-5:] + green[-5:])]), sorted(r["peak_mb"] for r in kin) or [0]
    used = [r["load"] for r in green[-5:] + mine[-5:] if r.get("load")]
    load = min(cpu, max([*used, cpu / 3])) if green and used else max(cpu / 2, min([cpu, *used]) if used else 0)

    def more(mb):
        return int(mb * 1.25) + 100
    if green:
        return max(300, more(own)), load
    # one big job does not make the next ten look big: the second most of them, when there are enough
    return max(600, more(max(own, like[-2 if len(like) > 4 else -1]))) if kin or mine else 0, load


def remember(row: dict):
    """Names and numbers of a job that ended; never the command itself."""
    with contextlib.suppress(OSError), open(state("history.jsonl"), "a") as f:
        f.write(json.dumps(row) + "\n")


def age(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds} s" if seconds < 100 else f"{seconds // 60} min" if seconds < 6000 else f"{seconds // 3600} h"


def plain(text, most=300) -> str:
    """One printable line: what a machine says about itself may reach a screen or a log."""
    return re.sub(r"\s+", " ", "".join(c if c.isprintable() else " " for c in str(text)))[:most].strip()
