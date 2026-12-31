"""The clean copy of a project: which files go, which stay and why, and their bytes as they were checked."""
import contextlib
import hashlib
import os
import stat
import subprocess
import tempfile
import tomllib
from pathlib import Path

from . import rules
from .config import Stop, state

YOURS = ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM")            # where your own git settings are, with what you always ignore
MB = 1 << 20
MAX_FILE, MAX_FILES = 100 * MB, 100_000
IGNORED = "git ignores it"
FIRM = (IGNORED, "a link that", "over ", "it cannot be read", "a name that", "`never`", "a git project")        # `allow` changes nothing here


def git(top, *args) -> bytes:
    """Runs git so that nothing the project configured is started by it: no hook, no watcher, and no fetching of missing parts."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k in YOURS}
    try:
        r = subprocess.run(["git", "-c", "core.fsmonitor=", "-c", "core.hooksPath=/dev/null", "-C", str(top), *args],
                           capture_output=True, env=env | {"GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "none"}, timeout=120)
    except FileNotFoundError:
        raise Stop("git is not installed here") from None
    if r.returncode:
        raise Stop(f"git {args[0]} did not work in {top}: {r.stderr.decode(errors='replace').strip()[:200]}")
    return r.stdout


def project(folder: Path, never=()) -> Path:
    """The top of the git project around `folder`, refused when nothing may be sent from there."""
    try:
        top = Path(os.path.realpath(os.fsdecode(git(folder, "rev-parse", "--show-toplevel").rstrip(b"\n"))))
    except Stop as e:
        if "not a git repository" in str(e):
            raise Stop(f"{folder} is no git project, and a copy holds what git knows. `git init` makes it one") from None
        raise
    # the folder as it was typed: a Mac takes ~/projects for ~/Projects
    here = next((p for p in (folder, *folder.parents) if (p / ".git").exists()), None)
    if not here or not os.path.samefile(here, top):
        raise Stop(f"the git settings here (core.worktree) lead to {top}, another folder: nothing is sent")
    top = here
    if top in (Path("/"), Path(os.path.realpath(Path.home()))):
        raise Stop(f"{top} is your home folder or the whole disk, no project: nothing is sent from there")
    shut = Never(never)
    home = Path(home_of(top))               # a worktree of a project under `never` is that project
    if bad := next((p for p in (top, *top.parents, home, *home.parents) if shut.is_one(p)), None):
        raise Stop(f"nothing is sent from {bad} (`never` in your settings)")
    return top


class Never:
    """The folders of `never`, known by what they are on the disk and not by how they are written (a Mac takes ~/Private for
    ~/private)."""
    def __init__(self, never):
        self.ids, self.seen = {i for n in never if (i := self.what(n))}, {}

    @staticmethod
    def what(path):
        with contextlib.suppress(OSError):
            st = os.stat(path)
            return st.st_dev, st.st_ino
        return None

    def is_one(self, path) -> bool:
        if path not in self.seen:
            self.seen[path] = self.what(path) in self.ids
        return self.seen[path]

    def holds(self, top: Path, rel: str) -> bool:
        """Whether top/rel is one of them or lies in one."""
        parts = rel.split("/")
        return bool(self.ids) and any(self.is_one(f"{top}/{'/'.join(parts[:n])}") for n in range(1, len(parts) + 1))


def home_of(top: Path) -> str:
    """The repository a git worktree belongs to: all worktrees of one learn from each other."""
    common = os.path.realpath(top / os.fsdecode(git(top, "rev-parse", "--git-common-dir").rstrip(b"\n")))
    return common.removesuffix("/.git") or "/"


def allowed(top: Path) -> list[str]:
    """`allow` in the project's .workshed.toml: files that go although a rule holds them back. It counts for a file as the last commit
    has it (`committed`). What you wrote into it since, also when it is staged, and new files (.env) go only when you say so: --allow."""
    file = top / ".workshed.toml"
    try:
        given = tomllib.loads(file.read_text())
    except FileNotFoundError:
        return []
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise Stop(f"{file} cannot be read: {e}") from None
    allow = given.pop("allow", [])
    if given or not isinstance(allow, list) or not all(isinstance(a, str) for a in allow):
        raise Stop(f'{file} holds one line:  allow = ["path/of/a/file", "folder/*.pem"]')
    return allow


def committed(top: Path, repo: str, rel: str) -> str | None:
    """The blob id of a file in the last commit of its repository, `repo` below top: "", or a submodule's folder with its slash."""
    name = rel.removeprefix(repo)
    with contextlib.suppress(Stop):         # no commit yet
        for row in git(top / repo, "--literal-pathspecs", "ls-tree", "-z", "HEAD", "--", name).split(b"\0"):
            meta, _, raw = row.partition(b"\t")
            if os.fsdecode(raw) == name:
                return meta.split()[2].decode()
    return None


def listing(top: Path, below: str = "") -> tuple[dict, set, list]:
    """What git says about the project: -> ({tracked path: its repository, as `below`}, new paths, ignored paths), submodules included."""
    def names(out: bytes):
        return [below + os.fsdecode(raw) for raw in out.split(b"\0") if raw]
    tracked, inner = {}, []
    for row in git(top, "ls-files", "-s", "-z").split(b"\0"):
        if row:
            meta, _, raw = row.partition(b"\t")
            rel = os.fsdecode(raw)
            if meta.startswith(b"160000"):
                inner.append(rel)
            else:
                tracked[below + rel] = below
    new = set(names(git(top, "ls-files", "-z", "-o", "--exclude-standard")))
    ignored = names(git(top, "ls-files", "-z", "-o", "-i", "--exclude-standard", "--directory"))
    for rel in inner:
        if (top / rel / ".git").exists() and not (top / rel).is_symlink():       # else it was never checked out
            t, n, i = listing(top / rel, f"{below}{rel}/")
            tracked, new, ignored = tracked | t, new | n, ignored + i
    return tracked, new, ignored


def open_inside(top: int, rel: str, flags: int, make=False) -> int:
    """Opens top/rel without following a link anywhere on the way. `top` is an open folder; make: missing folders are made."""
    *folders, name = rel.split("/")
    if {"", ".", ".."} & {*folders, name}:
        raise OSError(f"{rel} is no plain path")
    at = os.dup(top)
    try:
        for part in folders:
            if make:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, 0o755, dir_fd=at)
            deeper = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=at)
            os.close(at)
            at = deeper
        return os.open(name, flags | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644, dir_fd=at)
    finally:
        os.close(at)


def named(rel: str, patterns) -> bool:
    return rel in patterns or rules.hit(patterns, [rel])


def shown(name: str) -> str:
    """A file's name for the screen: one a stranger chose may hold signs that steer a terminal, or a second line."""
    return "".join(c if c.isprintable() else "?" for c in name)


class Bodies:
    """The files' bytes as they were checked, in one nameless file on disk: what is sent is what was checked, whatever
    happens to the folder while the job waits."""
    def __init__(self):
        self.file, self.at = tempfile.TemporaryFile(), {}

    def __setitem__(self, rel: str, body: bytes):
        self.at[rel] = (self.file.seek(0, 2), len(body))
        self.file.write(body)

    def __getitem__(self, rel: str) -> bytes:
        start, size = self.at[rel]
        self.file.seek(start)
        return self.file.read(size)

    def total(self) -> int:
        return sum(size for _, size in self.at.values())


class Checked:
    """Which contents passed the rules before, so that they are not read through again. Another version of the rules begins anew."""
    def __init__(self):
        self.file = state("cache", "checked-" + hashlib.sha256(Path(rules.__file__).read_bytes()).hexdigest()[:12])
        self.known = set(self.file.read_text().split()) if self.file.exists() else set()
        self.fresh = []

    def save(self):
        if self.fresh:
            for old in set(self.file.parent.glob("checked-*")) - {self.file}:
                old.unlink(missing_ok=True)
            with open(self.file, "a") as f:
                f.write("".join(f"{x}\n" for x in self.fresh))


def copy_of(top: Path, part: str = ".", max_mb: int = 500, never=(), said=()) -> tuple[dict, Bodies, list, list]:
    """The project, or only its folder `part`. said: what --allow lets through.
    -> ({path: [git's blob id, "x" program | "-" file | "link", size]}, the bytes, [(path, why it stays)], [path let through])."""
    tracked, new, ignored = listing(top)
    allow, shut = allowed(top), Never(never)
    files, data, passed, checked, size = {}, Bodies(), [], Checked(), 0
    stays = [(p, IGNORED) for p in ignored if part == "." or p.startswith(part + "/")]
    root = os.open(top, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for rel in sorted({*tracked, *new}):
            if part != "." and not rel.startswith(part + "/"):
                continue
            known, let, why, body, kind = rel in tracked, named(rel, said), None, b"", "-"           # let None: nobody can allow this
            try:
                rel.encode()
                if shut.holds(top, rel):
                    why, let = "`never` in your settings", None
                elif rel.endswith("/"):
                    why, let = "a git project of its own: a submodule would go along", None
                elif os.path.islink(top / rel):
                    target = os.readlink(top / rel)
                    inside = os.path.normpath(os.path.join(os.path.dirname(rel), target))
                    if os.path.isabs(target) or inside.split("/")[0] == "..":
                        why = "a link that leaves the project"
                    body, kind = target.encode(), "link"
                elif not (why := rules.why_name(rel, known)) or let:
                    with open(open_inside(root, rel, os.O_RDONLY | os.O_NONBLOCK), "rb") as f:
                        st = os.fstat(f.fileno())
                        if not stat.S_ISREG(st.st_mode):
                            continue                                # a socket or a pipe
                        if st.st_size > MAX_FILE:
                            why, let = f"over {MAX_FILE // MB} MB", None
                        else:
                            body, kind = f.read(), "x" if st.st_mode & 0o100 else "-"
            except UnicodeEncodeError:
                rel, why, let = ascii(rel), "a name that is not UTF-8", None
            except (FileNotFoundError, NotADirectoryError):         # deleted, but not committed yet
                continue
            except OSError as e:
                why, let = f"it cannot be read ({e.strerror or e})", None
            blob = hashlib.sha1(b"blob %d\0" % len(body) + body).hexdigest()
            if not why and kind != "link":
                # what the rules say depends on the content, on the path's kind and on whether git knows it
                seen = hashlib.sha1(f"{blob} {rel} {known}".encode()).hexdigest()
                if seen not in checked.known:
                    why = rules.why_body(rel, body, known)
                    if not why:
                        checked.fresh.append(seen)
            if why and let is False and known and named(rel, allow):
                let = committed(top, tracked[rel], rel) == blob
            if why and not (let and kind != "link"):
                stays.append((rel, why))
                continue
            if why:
                passed.append(rel)
            files[rel], data[rel] = [blob, kind, len(body)], body
            size += len(body)
            if size > max_mb * MB or len(files) > MAX_FILES:
                raise Stop(f"this copy is over {max_mb} MB or {MAX_FILES:,} files. Big files git does not need go into .gitignore; "
                           f"`--only` sends just this folder; max_mb under [copy] in your settings raises the limit")
    finally:
        os.close(root)
    checked.save()
    for x in said:
        if not any(named(rel, [x]) for rel in files):
            why = next((w for rel, w in stays if named(rel, [x]) or rel.endswith("/") and x.startswith(rel)), None)
            raise Stop(f"--allow {x}: " + (f"it stays all the same ({why})" if why else "there is no such file in this copy"))
    if not files:
        raise Stop("there is nothing to send here" + (f": {summary(stays)}" if stays else ""))
    return files, data, stays, passed


def summary(stays: list, most=5) -> str:
    """What stays, in one line; what git ignores is only counted."""
    rows = [f"{shown(rel)} ({shown(why)})" for rel, why in stays if why != IGNORED]
    more = [f"{len(rows) - most} more"] if len(rows) > most else []
    ignored = len(stays) - len(rows)
    return "; ".join([*rows[:most], *more, *([f"{ignored} ignored by git"] if ignored else [])])
