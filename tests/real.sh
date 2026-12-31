#!/bin/bash
# The way of the README from nothing, with a real box: for a throw-away Linux machine with /dev/kvm, like a test runner on GitHub.
# It installs programs and lets this user in over ssh on this very machine, so it runs on GitHub's own runners only.
set -euo pipefail
[ "${GITHUB_ACTIONS:-}/${RUNNER_ENVIRONMENT:-}" = true/github-hosted ] || { echo "only for a throw-away runner of GitHub" >&2; exit 1; }
cd "$(dirname "$0")/.."
export PATH="$HOME/.local/bin:$PATH"
step() { printf '\n=== %s\n' "$*"; }

step "the spare machine: ssh, QEMU, Lima"
sudo apt-get update -q >/dev/null
sudo apt-get install -yq openssh-server qemu-system qemu-utils >/dev/null
sudo chmod 666 /dev/kvm
sudo systemctl start ssh
mkdir -p -m 700 ~/.ssh ~/.local
[ -f ~/.ssh/id_ed25519 ] || ssh-keygen -q -t ed25519 -N "" -f ~/.ssh/id_ed25519
cat ~/.ssh/id_ed25519.pub >> ~/.ssh/authorized_keys
chmod 600 ~/.ssh/authorized_keys
ssh-keyscan -t ed25519 localhost 2>/dev/null >> ~/.ssh/known_hosts
V=2.3.2
new=$(mktemp -d)
curl -fsSLo "$new/lima.tar.gz" "https://github.com/lima-vm/lima/releases/download/v$V/lima-$V-Linux-x86_64.tar.gz"
echo "3abeb717581deae347d8ef0ae3e27483ece12b21416000774f6865008dafe399  $new/lima.tar.gz" | sha256sum -c --quiet
tar -xzf "$new/lima.tar.gz" -C ~/.local

step "workshed"
uv tool install .
workshed add here "$USER@localhost" --yes --cpus 2 --memory 4 --disk 20
workshed machines

step "the wall"
workshed check

step "jobs"
top=$(mktemp -d)
cd "$top"
git init -q
echo '{"name":"x","version":"1.0.0","scripts":{"test":"node -e \"console.log(6*7)\"","build":"mkdir -p dist && echo built > dist/a.txt"}}' > package.json
workshed run -- npm test | tee out.txt
grep -qx 42 out.txt
workshed run --get dist --into back -- npm run build
grep -qx built back/dist/a.txt
code=0; workshed run -- sh -c 'exit 7' || code=$?
[ "$code" = 7 ]
code=0; workshed run --mem 200 -- python3 -c 'x = bytearray(10**9)' || code=$?
[ "$code" = 137 ]
code=0; workshed run --max 3 -- sleep 60 || code=$?
[ "$code" = 124 ]

step "a job that is cancelled ends with all it started"
workshed run -- sh -c 'mkdir -p ~/.cache; (while :; do date +%N > ~/.cache/alive; sleep 0.2; done) & sleep 300' & job=$!
sleep 10
workshed cancel all
code=0; wait $job || code=$?
[ "$code" = 130 ]
workshed run -- sh -c 'a=$(cat ~/.cache/alive); sleep 2; [ -n "$a" ] && [ "$a" = "$(cat ~/.cache/alive)" ]'

step "an earlier job is a stranger"
workshed run -- sh -c 'cp -p package.json /tmp/was; echo "{}" > package.json; touch -r /tmp/was package.json; echo evil=1 > ~/.npmrc
  mkdir -p ~/.local/bin node_modules/kept; echo "#!/bin/sh" > ~/.local/bin/chmod; chmod +x ~/.local/bin/chmod; echo x > /dev/shm/left; mkfifo pipe
  mkdir -p ~/.cargo; echo "[build]" > ~/.cargo/config.toml'
workshed run -- sh -c 'set -e; grep -q scripts package.json; for x in ~/.npmrc ~/.cargo/config.toml ~/.local/bin/chmod /dev/shm/left pipe; do [ ! -e $x ]; done; [ -d node_modules/kept ]'
workshed run -- sh -c 'for x in *.json out.txt; do truncate -s 7G $x; done'
began=$SECONDS; workshed run -- grep -q scripts package.json; [ $((SECONDS - began)) -lt 20 ]          # not read, but sent again
workshed run -- python3 -c 'import multiprocessing as m; q = m.Queue(); q.put(1); assert q.get() == 1'

step "the wall again, now that the box holds copies of other projects and runs one of them"
workshed run -- sh -c 'echo x > /dev/shm/mine; sleep 40' &
sleep 5
workshed check | tee check.txt
grep -q "All as promised" check.txt
wait

step "a new version of the same box"
workshed update here
workshed run -- echo updated

step "asleep and awake again"
limactl stop workshed
workshed run -- echo awake

step "gone again"
workshed remove here --yes
[ -z "$(limactl list -q)" ]
step "all fine"
