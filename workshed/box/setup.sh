#!/bin/bash
# Turns a fresh Ubuntu 24.04 box into a work box. `workshed add` and `workshed update` run it as root in the box, as often as
# you like:   setup.sh <folder with box.py, setup.sh, want.json, shut and door.pub>
# What it leaves behind: the wall (nothing in the box can open a connection to a private network or the machine it runs on), the
# tools jobs expect, a door for your computer that only starts box.py, and the switch-off when idle.
set -euo pipefail
from=$(readlink -f "${1:?the folder with box.py}")
# It rewrites the firewall and root's ssh door, so it runs in a box and nowhere else. Lima calls its machines lima-<name>.
if [[ $(hostname) != lima-* ]]; then echo "this is not a box made by Lima: nothing was changed" >&2; exit 1; fi
export DEBIAN_FRONTEND=noninteractive
NODE=v26.15.1 COREPACK=0.37.0 UV=0.14.0 MISE=v2026.12.22
corepack=6d6d915f2ff791d251248003ba839842735be525adec278f7058755c51f5ef60
case $(uname -m) in                                                 # the sha256 of what is fetched
  aarch64) arch=arm64
           node=47740c479c839dec174bfffccda8207540211c4d33031759fa168472f2fa6420
           uv=8c02faed8eca1fba99194a9ee56c4795ff78d894bb28559cc2898257d7a88fef
           mise=bd96a50b5d339bd5e95792fb179036ac97fcd42ae2dbe751ca84bfd8a614aa41;;
  x86_64)  arch=x64
           node=382e7f8a496c242fcfa2063d23d7904cb5b0629a6cb059e26548f047511e41ae
           uv=5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9
           mise=6fccfeffe5fc872215209080c227cd2fd7705eb6d586fec0b4508f8fe06ce0ed;;
  *) echo "no tools for $(uname -m)" >&2; exit 1;;
esac
say() { echo "box: $*" >&2; }

# 1. The wall, before anything else is fetched. Any package of a job runs in here, and a home network trusts what is inside it.
#    `out` is for the box's own programs. Names and the address lease: only by the system's own two. Root's answers from the ssh
#    door always pass (the connection this very script comes in on is older than the wall, which would else take its next answer
#    for a new connection and hold it for minutes). `in` and `through` are for the jobs, each in a network of its own (box.py,
#    network()): names from this box, the internet, nothing else. A job hears the first no from that network of its own; what
#    stands here is the second one, for whatever gets past the first.
wall() {
local v4; v4=$(grep -v : "$from/shut" | paste -sd, -)
[ -n "$v4" ] || { echo "the list of shut addresses is empty" >&2; exit 1; }
cat > /etc/nftables.conf <<N
#!/usr/sbin/nft -f
table inet workshed
delete table inet workshed
define shut = { $v4 }
table inet workshed {
  chain out {
    type filter hook output priority 0; policy accept;
    ct state established,related accept
    tcp sport 22 meta skuid 0 accept
    oifname "lo" accept
    meta skuid "systemd-resolve" meta l4proto { tcp, udp } th dport 53 accept
    meta skuid "systemd-network" udp dport { 67, 547 } accept
    ip daddr { 127.0.0.0/8, \$shut } counter reject with icmpx admin-prohibited
    icmpv6 type { nd-router-solicit, nd-neighbor-solicit, nd-neighbor-advert } accept
    ip6 daddr { ::/96, ::ffff:0.0.0.0/96, 64:ff9b::/96, fc00::/7, fe80::/10, ff00::/8 } counter reject with icmpx admin-prohibited
  }
  chain in {
    type filter hook input priority 0; policy accept;
    iifname "job*" meta l4proto { tcp, udp } th dport 53 accept
    iifname "job*" counter reject with icmpx admin-prohibited
  }
  chain through {
    type filter hook forward priority 0; policy drop;
    tcp flags syn tcp option maxseg size set rt mtu         # answers no bigger than this box's own way out takes
    ct state established,related accept
    iifname "job*" ip daddr != \$shut accept
    counter reject with icmpx admin-prohibited
  }
  chain nat {
    type nat hook postrouting priority 100;
    iifname "job*" masquerade
  }
}
N
nft -f /etc/nftables.conf; systemctl enable -q nftables
echo 'net.ipv4.ip_forward = 1' > /etc/sysctl.d/90-workshed.conf; sysctl -q -p /etc/sysctl.d/90-workshed.conf
install -d -m 0755 /opt/workshed /etc/systemd/resolved.conf.d               # 10.213.255.1: NAMES in box.py
install -m 0644 "$from/shut" /opt/workshed/shut
printf '[Resolve]\nDNSStubListenerExtra=10.213.255.1\n' > /etc/systemd/resolved.conf.d/workshed.conf
printf 'nameserver 10.213.255.1\noptions edns0\n' > /opt/workshed/resolv.conf
systemctl restart systemd-resolved; }
install -d -m 0700 /run/workshed; touch -d '+40 minutes' /run/workshed/busy        # not to fall asleep in the middle of this
command -v nft >/dev/null || { apt-get update -q >/dev/null; apt-get install -yq --no-install-recommends nftables >/dev/null; }
wall
say "the wall is up"
# Asleep when idle (box.py says after how long). This early, so that a setup that breaks off leaves no box that stays on for ever.
install -m 0755 "$from/box.py" /opt/workshed/box.py
printf '[Service]\nType=oneshot\nExecStart=/opt/workshed/box.py idle\n' > /etc/systemd/system/workshed-idle.service
printf '[Timer]\nOnBootSec=60\nOnUnitActiveSec=60\n[Install]\nWantedBy=timers.target\n' > /etc/systemd/system/workshed-idle.timer
systemctl daemon-reload; touch /etc/workshed-sleeps; systemctl enable -q --now workshed-idle.timer

# 2. Tools: Ubuntu's own packages, and four programs from their makers, each checked against its sum before it is used. Another
#    version of a language is a job's own business: uv and mise bring any, into the job's own folder.
want="git rsync curl ca-certificates xz-utils zstd unzip zip jq build-essential pkg-config python3 python3-venv python3-pip
  python3-dev libssl-dev libffi-dev zlib1g-dev procps iproute2 openssh-server libnss-systemd bc file gawk gnupg less locales lsof
  netcat-openbsd psmisc ripgrep sqlite3 uuid-runtime"
# What Playwright names for its three browsers on this Ubuntu. The browsers themselves come with a project's own version of it.
browsers="libasound2t64 libatk-bridge2.0-0t64 libatk1.0-0t64 libatspi2.0-0t64 libcairo2 libcups2t64 libdbus-1-3 libdrm2
  libfontconfig1 libfreetype6 libgbm1 libglib2.0-0t64 libnspr4 libnss3 libpango-1.0-0 libx11-6 libxcb1 libxcomposite1 libxdamage1
  libxext6 libxfixes3 libxkbcommon0 libxrandr2 libavcodec60 libcairo-gobject2 libgdk-pixbuf-2.0-0 libgtk-3-0t64 libpangocairo-1.0-0
  libx11-xcb1 libxcb-shm0 libxcursor1 libxi6 libxrender1 gstreamer1.0-libav gstreamer1.0-plugins-bad gstreamer1.0-plugins-base
  gstreamer1.0-plugins-good libatomic1 libavif16 libenchant-2-2 libepoxy0 libevent-2.1-7t64 libflite1 libgles2 libgstreamer-gl1.0-0
  libgtk-4-1 libharfbuzz-icu0 libharfbuzz0b libhyphen0 libicu74 libjpeg-turbo8 liblcms2-2 libmanette-0.2-0 libopus0 libpng16-16t64
  libsecret-1-0 libvpx9 libwayland-client0 libwayland-egl1 libwayland-server0 libwebp7 libwebpdemux2 libwoff1 libx264-164 libxml2
  libxslt1.1 xvfb fonts-dejavu-core fonts-liberation fonts-noto-core fonts-noto-color-emoji"
listed() { python3 -I -c 'import json, sys; print(*json.load(open(sys.argv[1]))[sys.argv[2]])' "$from/want.json" "$1"; }
extras=$(listed extras); want+=" $(listed packages)"
[[ " $extras " == *" browsers "* ]] && want+=" $browsers"
[[ " $extras " == *" postgres "* ]] && want+=" postgresql"
t=$(mktemp -d); trap 'rm -rf "$t"' EXIT
get() { curl -fsSL --retry 3 -o "$t/$1" "$2"; echo "$3  $t/$1" | sha256sum -c --quiet; }
if ! dpkg -s $want >/dev/null 2>&1; then
  say "installing tools (some minutes)"
  # a database a job needs it starts itself: only the programs, no server that runs all the time
  install -d -m 0755 /etc/postgresql-common/createcluster.d
  echo 'create_main_cluster = false' > /etc/postgresql-common/createcluster.d/workshed.conf
  apt-get update -q >/dev/null; apt-get install -yq --no-install-recommends $want >/dev/null
fi
for d in /usr/lib/postgresql/*/bin; do [ -d "$d" ] && ln -sf "$d"/* /usr/local/bin/; done      # else outside every PATH
[[ $(locale -a) == *en_US.utf8* ]] || locale-gen en_US.UTF-8 >/dev/null
if [ "$(/usr/local/bin/node -v 2>/dev/null)" != "$NODE" ]; then
  get node "https://nodejs.org/dist/$NODE/node-$NODE-linux-$arch.tar.xz" "$node"
  tar -xJf "$t/node" -C /usr/local --strip-components=1 --no-same-owner
fi
if [ "$(cat /usr/local/lib/node_modules/corepack/.version 2>/dev/null)" != "$COREPACK" ]; then          # pnpm and yarn
  get corepack "https://registry.npmjs.org/corepack/-/corepack-$COREPACK.tgz" "$corepack"
  d=/usr/local/lib/node_modules/corepack; rm -rf $d; install -d -m 0755 $d
  tar -xzf "$t/corepack" -C $d --strip-components=1 --no-same-owner; chmod -R a+rX $d
  chmod 0755 $d/dist/corepack.js; ln -sf $d/dist/corepack.js /usr/local/bin/corepack
  /usr/local/bin/corepack enable --install-directory /usr/local/bin pnpm yarn; echo "$COREPACK" > $d/.version
fi
if [ "$(/usr/local/bin/uv -V 2>/dev/null | cut -d' ' -f2)" != "$UV" ]; then
  get uv "https://github.com/astral-sh/uv/releases/download/$UV/uv-$(uname -m)-unknown-linux-gnu.tar.gz" "$uv"
  tar -xzf "$t/uv" -C "$t" --no-same-owner; install -m 0755 "$t"/uv-*-gnu/uv "$t"/uv-*-gnu/uvx /usr/local/bin/
fi
if [ "$(cat /opt/workshed/mise 2>/dev/null)" != "$MISE" ]; then
  get mise "https://github.com/jdx/mise/releases/download/$MISE/mise-$MISE-linux-$arch" "$mise"
  install -m 0755 "$t/mise" /usr/local/bin/mise; echo "$MISE" > /opt/workshed/mise
fi
if [ ! -f /swapfile ]; then fallocate -l 2G /swapfile; chmod 600 /swapfile; mkswap -q /swapfile; echo '/swapfile none swap sw 0 0' >> /etc/fstab; fi
swapon -a

# Ubuntu's updates: a box that sleeps most of the time cannot rely on a nightly job, so every setup brings them, once a day at
# most (`workshed machines` says when they are old). A new kernel starts with the next wake.
if [ -z "$(find /opt/workshed/updated -mtime -1 2>/dev/null)" ]; then
  say "Ubuntu's updates"
  apt-get update -q >/dev/null; apt-get upgrade --with-new-pkgs -yq >/dev/null; apt-get autoremove --purge -yq >/dev/null; apt-get clean
  touch /opt/workshed/updated
fi

# 3. The door for jobs: at it your computer's key for this box starts box.py and nothing else. A second computer adds its own.
install -m 0644 "$from/setup.sh" "$from/want.json" /opt/workshed/       # box.py reads both: a box with other tools takes no job
install -d -m 0700 /root/.ssh; keys=/root/.ssh/authorized_keys
door=$(cut -d' ' -f1,2 "$from/door.pub")
[[ $door =~ ^ssh-ed25519\ [A-Za-z0-9+/=]{68}$ ]] || { echo "door.pub is no ssh-ed25519 key" >&2; exit 1; }
{ grep -s '^restrict,command="/opt/workshed/box.py" ' "$keys" | grep -vF "$door" || true
  printf 'restrict,command="/opt/workshed/box.py" %s\n' "$door"; } > "$t/keys"
install -m 0600 "$t/keys" "$keys"
cat > /etc/ssh/sshd_config.d/10-workshed.conf <<'S'
PermitRootLogin forced-commands-only
PasswordAuthentication no
KbdInteractiveAuthentication no
ClientAliveInterval 15
ClientAliveCountMax 4
MaxStartups 100
S
systemctl reload ssh 2>/dev/null || systemctl restart ssh
# Lima tells the box at every start that it is a new machine, and a new machine makes itself new ssh keys: your computer would
# refuse it after its first sleep.
echo 'ssh_deletekeys: false' > /etc/cloud/cloud.cfg.d/99-workshed.cfg

# 4. Without what a regular Ubuntu brings for disks, modems and nightly updates: not needed here, and jobs have the memory
for x in apt-daily.timer apt-daily-upgrade.timer unattended-upgrades multipathd.socket multipathd udisks2 ModemManager; do
  systemctl disable -q --now $x 2>/dev/null || true
done
touch /run/workshed/busy
echo "node $(node -v), python $(python3 -V | cut -d' ' -f2), $(nproc) cores, $(free -m | awk '/^Mem/{print $2}') MB, disk $(df -h / | awk 'NR==2{print $4}') free"
