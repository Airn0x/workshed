# How workshed is built

For people who want to change it. How to use it stands in the README.

| File | What it does |
|---|---|
| `workshed/cli.py` | the words you type, and the way of one job from waiting to its last line |
| `workshed/rules.py` | what may leave, by name and by content |
| `workshed/copy.py` | the clean copy: git's own list, checked, and the bytes as they were checked |
| `workshed/queue.py` | who may start now, and what a command needed the last times |
| `workshed/machines.py` | the fixed words for a machine; making, waking, updating a box |
| `workshed/job.py` | one try on one machine: the copy out, the output and the files back |
| `workshed/proof.py` | `workshed check` |
| `workshed/box/box.py` | the other half, in the box: admits a job, jails it, runs it, ends it |
| `workshed/box/setup.sh` | everything that is put into a box: the wall, the tools, the door |

## Decisions, and why

**No server anywhere.** A queue made of locked files is enough, because every caller sits on one computer. When a program dies, the
kernel drops its lock and the others go on. Nothing can be "down".

**The open connection is the job's lease.** However the caller ends (Ctrl-C, a closed lid, a dropped line), the job ends, with all
it started. So there are no orphans to clean up.

**The box admits, not the caller.** Two callers can never both take the last gigabyte: the box decides under one lock, also
when they sit on two computers. What ends jobs (`update`, `remove`, waking by force) asks the box first whether another computer's
jobs run there, and silence does not count as no: only waking gives a box up that has said nothing for ten minutes. `off --now`
does not ask, it is meant to end them.

**Two halves in the box.** Root reads one small header, decides, and starts the jail. Everything that parses bytes from outside runs
in the jail, as a user without rights that is thrown away afterwards.

**The wall stands twice.** The box's firewall refuses private addresses for the whole box. Each job also has its own network, whose
routes say no, and its unit refuses the same addresses. `workshed check` counts a silent address as a failure, and also an
"unreachable", which a router outside may have said. What counts is the "not permitted" of the job's own network; "unreachable" is
enough only for the box's own address, which the firewall shuts, and for IPv6, which a job does not have.

**The machine's own public addresses are shut too.** A job's connection to the machine it runs on would come from that machine
itself, which its firewall usually trusts. `add` and `update` read those addresses; the fixed list has the private ones.
So is the address the internet sees, because many routers answer there with their own pages when somebody inside asks.

**An earlier job is a stranger too.** What lies in a kept copy was written by other people's programs. So every file is compared by
its content with the list (dates and sizes are the job's to set), the home folder is emptied except for caches (and the settings inside those), and nothing of a job
stands early in `PATH`. The kept build folders remain a way from one job to the next of the same project; `--clean` closes it.

**The project may not loosen the rules for you.** `.workshed.toml` comes from whoever wrote the project. Its `allow` counts only for
a file exactly as the last commit has it. Your new files, and what you wrote into others, staged or not, need `--allow`, typed by
you.

**The copy is sent as it was checked.** The bytes are kept aside when they are checked, so a file that changes while a job waits
cannot slip through.

**How a job ended is told by the runner's exit code** when its own last words did not arrive. A job cut off in the middle of its
output is not started again by mistake.

**Memory is a promise, cores are shared.** A job gets a fixed amount of memory and is ended past it. Cores nobody else wants are
free to use; jobs are counted by the cores they really used before.

## Before you change the wall

Any package of a job runs behind it, and a home network trusts what is inside it. A change in `wall()` in `setup.sh`, in `JAIL`,
`shut()` or `network()` in `box.py`, or in `SHUT4` in `machines.py` needs a run of `workshed check` on a real machine, and a line in
the pull request that says what it now allows.
