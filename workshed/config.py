"""The one settings file, and where this program keeps what it learns.

  ~/.config/workshed/config.toml     yours: the machines, what every box holds, folders nothing leaves
  ~/.local/state/workshed/           the program's: keys of the boxes, sizes, history, the running jobs
"""
import ipaddress
import os
import re
import tomllib
from pathlib import Path

NAME = re.compile(r"[a-z][a-z0-9-]{0,19}")
HOST = re.compile(r"(?:[\w][\w.+-]*@)?[\w][\w.:-]*", re.A)              # never one that ssh would take for an option
PACKAGE = re.compile(r"[a-z0-9][a-z0-9+.-]{1,60}")
EXTRAS = ("browsers", "postgres")
START = """\
# workshed's settings. Every machine you add gets a section [machines.<name>].

[box]
# What every box has besides the usual tools (README.md lists them). After a change: workshed update
extras = []                 # "browsers" (for Playwright and Puppeteer), "postgres"
packages = []               # more Ubuntu packages, for example ["golang-go", "ffmpeg"]
blocked = []                # more addresses no job may reach, for example your office's ["203.0.113.0/24"]

[copy]
never = []                  # folders nothing is ever sent from, for example ["~/private"]
"""


class Stop(Exception):
    """A plain reason for the person, and the exit code beside it."""
    def __init__(self, why: str, code: int = 125):
        super().__init__(why)
        self.code = code


def folder(variable: str, usual: str) -> Path:
    return Path(os.environ.get(variable) or Path.home() / usual) / "workshed"


def config_file() -> Path:
    return folder("XDG_CONFIG_HOME", ".config") / "config.toml"


def state(*parts: str) -> Path:
    """A place in the program's own folder. The folder is readable for you alone."""
    top = folder("XDG_STATE_HOME", ".local/state")
    path = top.joinpath(*parts)
    top.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def check(where: str, given: dict, known: dict) -> dict:
    """The values of one section, with what is missing filled in. A wrong one is named, with what would be right."""
    out = {k: default for k, (default, _, _) in known.items()}
    for key, value in given.items():
        if key not in known:
            raise Stop(f"{config_file()}: `{key}` in [{where}] means nothing here. It knows: {', '.join(known)}")
        _, kind, words = known[key]
        try:
            out[key] = kind(value)
        except (ValueError, TypeError):
            raise Stop(f"{config_file()}: {key} = {value!r} in [{where}] should be {words}") from None
    return out


def text(rx, *only):
    def kind(value):
        if not isinstance(value, str) or not rx.fullmatch(value) or only and value not in only:
            raise ValueError
        return value
    return kind


def whole(low: int, high: int):
    def kind(value):
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise ValueError
        return value
    return kind


def several(kind):
    def kinds(value):
        if not isinstance(value, list):
            raise ValueError
        return [kind(v) for v in value]
    return kinds


def network(value) -> str:
    net = ipaddress.ip_network(value, strict=False)
    if net.version != 4 or net.prefixlen < 4:
        raise ValueError                        # a job has no IPv6 at all
    return str(net)


def yes_or_no(value) -> bool:
    if not isinstance(value, bool):
        raise ValueError
    return value


def path(value) -> str:
    return os.path.realpath(os.path.expanduser(value))


MACHINE = {
    "host": (None, text(HOST), "what you would type after `ssh`: user@address, or a name from ~/.ssh/config"),
    "cpus": (None, whole(1, 256), "a number of cores"),
    "memory": (None, whole(2, 1024), "a number of GB, 2 at least"),
    "disk": (40, whole(15, 4096), "a number of GB, 15 at least"),
    "port": (60022, whole(1024, 65535), "a free port on that machine, 1024 to 65535"),
    "on_battery": (False, yes_or_no, "true or false"),
}
BOX = {
    "extras": ([], several(text(re.compile("[a-z]+"), *EXTRAS)), f"a list of {' and '.join(EXTRAS)}"),
    "packages": ([], several(text(PACKAGE)), "a list of names of Ubuntu packages"),
    "blocked": ([], several(network), 'a list of IPv4 addresses or networks, like "203.0.113.0/24"'),
}
COPY = {
    "never": ([], several(path), "a list of folders"),
    "max_mb": (500, whole(1, 10_000), "a number of MB"),
}


def load() -> dict:
    """-> {"machines": {name: settings}, "box": ..., "copy": ...}. A missing file is an empty one."""
    file = config_file()
    try:
        raw = tomllib.loads(file.read_text())
    except FileNotFoundError:
        raw = {}
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise Stop(f"{file} cannot be read: {e}") from None
    if odd := set(raw) - {"machines", "box", "copy"}:
        raise Stop(f"{file}: [{min(odd)}] means nothing here. It knows: [machines.<name>], [box], [copy]")
    machines = {}
    for name, given in raw.get("machines", {}).items():
        if not NAME.fullmatch(name) or not isinstance(given, dict):
            raise Stop(f"{file}: a machine is a section [machines.<name>], its name small letters, digits and -")
        machines[name] = {"name": name} | check(f"machines.{name}", given, MACHINE)
        if not machines[name]["host"]:
            raise Stop(f'{file}: [machines.{name}] needs a line  host = "user@address"')
    return {"machines": machines, "box": check("box", raw.get("box", {}), BOX), "copy": check("copy", raw.get("copy", {}), COPY)}


def write(file: Path, content: str):
    new = file.with_name(file.name + ".new")
    new.write_text(content)
    os.replace(new, file)


def add_machine(name: str, settings: dict):
    """Adds a section at the end; all that stands in the file stays as it is."""
    file = config_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    before = file.read_text() if file.exists() else START
    lines = "".join(f"{k} = {repr(v).lower() if isinstance(v, bool) else v if isinstance(v, int) else chr(34) + v + chr(34)}\n"
                    for k, v in settings.items())
    write(file, before.rstrip("\n") + f"\n\n[machines.{name}]\n{lines}")


def drop_machine(name: str):
    """Takes the section [machines.<name>] out, up to the next section, and leaves the rest as it is."""
    file, out, inside = config_file(), [], False
    for line in file.read_text().splitlines(keepends=True):
        if head := re.match(r"\s*\[+\s*([^\]]+?)\s*\]", line):
            inside = head[1].replace('"', "").replace(" ", "") == f"machines.{name}"
        if not inside:
            out.append(line)
    content = "".join(out)
    if name in tomllib.loads(content).get("machines", {}):
        raise Stop(f"{file} is written in a way this cannot edit: take [machines.{name}] out by hand")
    write(file, content.rstrip("\n") + "\n")
