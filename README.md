# workshed

Run tests and builds on your spare machine, in a box that is shut off from your home network.

```console
$ workshed run -- bash -c 'npm install && npm test'
workshed: c7f4283d runs on mini (223 of 223 files sent, 746 KB)
...
  1317 passing (1s)
workshed: c7f4283d ended with 0 after 25.5 s, used about 292 of 1500 MB

$ workshed run -- npm test
workshed: e17b4b54 runs on mini (0 of 223 files sent, 0 KB)
...
  1317 passing (1s)
workshed: e17b4b54 ended with 0 after 1.6 s, used about 135 of 600 MB
```

That is [Express](https://github.com/expressjs/express) and its own tests, sent to a spare Mac: once from nothing, once again.

An old Mac mini or a Linux PC in a corner is enough. Your project is copied there, the command runs, and its output and exit code
come back as if it had run here. Several jobs run side by side, each with its own `localhost`, so five coding agents can all serve
on port 3000.

- **Your keys stay here.** Every text in the project is read before it leaves. One in which an API key, a private key or a written-out
  password is found stays, and you are told which ([the rules](#what-stays-on-your-computer)).
- **Your network is shut off.** Jobs run in a virtual machine. They reach the internet, but not your router, your NAS, your
  tailnet or the machine they run on. `workshed check` tries it on your own network.
- **Nothing runs when you don't.** No server, no agent, no port open to your network. The virtual machine sleeps after five idle minutes and wakes
  for the next job.

## First job in three steps

**1. On the spare machine:** let your computer in by ssh, and install [Lima](https://lima-vm.io), which makes the virtual machine.

| Mac | Linux (needs `/dev/kvm`) |
|---|---|
| macOS 13 or newer. System Settings, General, Sharing: switch on Remote Login | `sudo apt install openssh-server curl qemu-system qemu-utils` |
| `brew install lima` | `sudo usermod -aG kvm $USER`, then log in again |
| | Lima: `brew install lima`, or the one line `workshed add` shows you |

It needs 20 GB of free disk. A machine that puts itself to sleep is not there for jobs: switch that off in its energy settings.

**2. On your computer** (Mac or Linux; `ssh me@192.168.1.20` must work without a password, `ssh-copy-id` does that. Another ssh
port or key: give the machine a name in `~/.ssh/config` and use that name):

```sh
uv tool install git+https://github.com/Airn0x/workshed@v0.1.0      # or: pipx install git+https://...
workshed add mini me@192.168.1.20                                  # shows a plan, asks, then takes about five minutes
```

**3. In any git project:**

```sh
workshed run -- bash -c 'npm ci && npm test'
```

One run is the whole recipe: what is installed on your computer, `node_modules` too, does not go along.

## Everyday use

```sh
workshed run -- npm test                              # what an earlier run installed is still there
workshed run --get dist -- npm run build              # bring files back, into workshed-out/<job>
workshed run --dry                                    # what would be sent and what stays; runs nothing
workshed ps                                           # what runs and waits;  workshed cancel <id>
workshed machines                                     # what is free where
workshed off mini                                     # you need it yourself;  workshed on mini
```

- The copy is your folder as it is now, uncommitted changes and new files included, without what git ignores and without `.git`.
- The project's files are the same as yours in every run. Build folders stay (`node_modules`, `.venv`, `target`, `.next`, `.cache`),
  and what tools fetched, one set per machine and folder. So code you do not trust can leave something in them for your next run:
  `--clean` starts from nothing.
- Leave the memory out. workshed learns what a command needs, and starts it again with more when the first guess was too small.
- A machine that goes away loses only the job: it starts again elsewhere. For a job that must never run twice, add `--once`.
- No machine there, or no room in time, is exit code **75**: nothing ran, so it is no red test. `workshed --help` lists the others.
- Puppeteer and Chrome need `args: ["--no-sandbox"]` in a job: it has no rights to build a second box inside this one.

The box is Ubuntu 24.04 with git, a C compiler, Python 3.12, Node 26 with npm, pnpm and yarn, and [uv](https://docs.astral.sh/uv/)
and [mise](https://mise.jdx.dev) for any other version of any language (`workshed run -- mise exec go@1.26 -- go test ./...`).

## What stays on your computer

| | |
|---|---|
| By content | private keys, and tokens of 25 services by their shape: AWS, GitHub, Stripe, Google, Slack, npm ... (one exception: the key of a test certificate that git tracks) |
| By content, outside tests, and outside docs and examples that git tracks | a password or token written out beside its name, or inside an address |
| New files, until you `git add` them | names of secrets (`.env`, `*.pem`, `id_rsa` ...), databases, dumps, archives, logs |
| Always | what git ignores, links that lead out of the project, another git project inside this one, folders you list under `never` |

Pictures, fonts, sound, video and archives are not opened.

In eight well-known projects with 24,000 files (Rails, Django, cal.com, Vite ...) these rules held back 5 files, mostly for examples in
comments.
When a file may go all the same: `workshed run --allow tests/key.pem -- npm test`. For files as your last
commit has them it can stand in the project's `.workshed.toml` for good: `allow = ["tests/key.pem"]`. That frees no new file and
nothing you wrote into one since; what you commit counts as part of the project. Each run says which files went that way.

## What the box protects, and what it does not

A job runs other people's programs: every npm or pip package is one. This is what stands between them and you.

**It protects:**
- your files and keys: the box shows no folder of the machine, and never gets your ssh keys;
- your network: private, home and tailnet addresses, the machine itself, cloud metadata and the public address of your connection
  (when it can be found out, `add` says so if not) are refused twice, by the firewall of the box and for each job by itself;
- other jobs: each one is a throw-away user with its own folder and network, without any rights;
- what comes back: only files you asked for, no links, and none of the names we know that git, your shell, an editor or a coding
  agent would obey (`.git`, `.envrc`, `CLAUDE.md` ...).

**It does not protect:**
- the code itself. A job can read the copy of your project and has the internet. Do not run a project you must keep secret beside
  packages you do not trust;
- against a hole in the Linux kernel. Who becomes root in the box can take its firewall down, and is then in your network, though
  still not on your machine;
- your router's own pages, when your connection gets a new public address: many routers show them there to those inside.
  `workshed check` finds out, `workshed update` shuts the new one;
- names in your network: a job can ask your DNS server whether `nas.lan` exists, though not talk to it;
- what a rule cannot see: a password made of letters only or with letters like ü, a key of a service the rules do not know, names
  of people, a secret inside a picture;
- you, from the results. They are the work of a program from outside: look at them as data.

workshed has no telemetry. `add`, `update` and `check` ask Cloudflare for the address your network has on the internet. To make and
update a box, its image and tools are fetched from Ubuntu's servers, nodejs.org, registry.npmjs.org and github.com: all but
Ubuntu's own packages in one exact version, with its checksum.

Your computer reaches the spare machine with your own ssh, so whoever has your account has that machine too, as before.
It has not been reviewed by anyone independent. Found a hole? [SECURITY.md](SECURITY.md).

## Settings

One file, `~/.config/workshed/config.toml`, for any number of machines. `workshed add` writes the first part for you.

```toml
[machines.mini]
host = "me@192.168.1.20"      # what you type after ssh, also a name from ~/.ssh/config
cpus = 4                      # what its box may use while a job runs
memory = 6                    # GB

[machines.old-laptop]
host = "laptop"
cpus = 6
memory = 8
on_battery = true             # wake it on battery too

[box]
extras = ["browsers", "postgres"]       # what Playwright and Puppeteer need; a database for tests
packages = ["ffmpeg"]                   # any Ubuntu package
blocked = ["203.0.113.0/24"]            # more addresses no job may reach

[copy]
never = ["~/private"]                   # nothing is ever sent from here
```

After a change under `[box]`, or to `cpus` and `memory`: `workshed update`. The size of the disk and the port are chosen once, with
`workshed add ... --disk 60 --port 60022`. A machine you write in here by hand still needs `workshed add <name>`.

Several computers can share a spare machine. They need the same version of workshed and the same `[box]` part.

A new version: the install line again with its number, then `workshed update`. Until then jobs end with 125 and say so.

## For coding agents

Put this into your `CLAUDE.md` or `AGENTS.md`:

> Run tests, builds and type checks with `workshed run -- <command>`, as one command that also installs what it needs. Exit code 75
> means nothing ran: say so and ask before you run it on this computer. The last line says how it ended.

## What it does not do

- **Mac and Windows programs.** Jobs run on Linux. No Xcode, no `.exe`.
- **Windows as the spare machine.** Not yet. Typing `workshed` inside WSL2 should work; nobody has tried it.
- **Rented servers.** Most cannot run a virtual machine inside themselves (`/dev/kvm` is missing).
- **Docker inside a job, and GPUs.** A job has no rights to start containers. For a test database use `extras = ["postgres"]`.

Other tools in this corner: [Takt](https://github.com/crmne/takt) has a dashboard, GPUs, Windows and macOS jobs, and a coordinator
that runs all the time. [rr](https://github.com/rileyhilliard/rr) splits one test suite over many machines, without a sandbox.
[Crabbox](https://github.com/openclaw/crabbox) rents the machines for you.

## Taking it away

```sh
workshed remove mini            # deletes the virtual machine on it
uv tool uninstall workshed
rm -r ~/.config/workshed ~/.local/state/workshed
```

On the spare machine Lima itself stays, and the Ubuntu image it downloaded: `limactl prune` deletes that.

## Working on it

Python 3.11 or newer, no dependencies. `uvx pytest@9.2.0` runs everything that needs no machine; `workshed check` tests a real one.
How it is built: [docs/design.md](docs/design.md). [MIT](LICENSE).
