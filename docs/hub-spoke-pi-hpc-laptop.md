# Hub & Spoke: Pi + HPC cluster + laptop

Opinionated setup guide for a three-node schist hub-spoke deployment:
- **Pi** as the hub (bare git repo with pre-receive hook ACL enforcement)
- **An HPC cluster** as a spoke (uv + venv, or Singularity as fallback)
- **A laptop** (Apple Silicon Mac) as a spoke
- **GitHub** as an optional backup mirror

For the general hub-spoke concepts and troubleshooting, see [hub-spoke-setup.md](./hub-spoke-setup.md).

## 1. Topology Overview

```
                  ┌─────────────┐
                  │   Pi (Hub)  │
                  │ bare repo + │
                  │ pre-receive │
                  └──────┬──────┘
                    SSH  │  SSH
              ┌─────────┼─────────┐
              │                   │
      ┌──────────────────┐   ┌──────────────────┐
      │  Laptop (Spoke)  │   │   HPC (Spoke)    │
      │ scope: flat      │   │ scope: flat      │
      │ writes: research/│   │ writes: research/│
      │ notes/, ...      │   │ notes/, ...      │
      └──────────────────┘   └──────────────────┘
              │                   │
              └─────────┬─────────┘
                        │
                 GitHub (mirror)
```

Two options:

**Option A (recommended):** Pi bare repo as hub. Full ACL enforcement via pre-receive hook. The hub rejects any push that writes outside the spoke's declared scope.

**Option B (quick start):** GitHub as hub. Simpler setup but no ACL enforcement -- GitHub SaaS does not run custom hooks. Scope isolation is trust-based. Fine for a single user; do not use for multi-user deployments.

## 2. Hub Setup (Option A -- Pi)

```bash
# On Pi, create the bare hub
schist init --hub \
  --hub-path ~/git/vault.git \
  --name research \
  --participant pi \
  --participant laptop \
  --participant hpc
```

This creates `~/git/vault.git` as a bare repo, installs `hooks/pre-receive`, and seeds an initial commit with `vault.yaml`. Each participant gets `scope_convention: flat` and write access to the declared content-axis directories, plus read access to everything.

### SSH setup

```bash
# On each spoke, generate a dedicated key
ssh-keygen -t ed25519 -f ~/.ssh/schist_spoke

# On Pi, pin each public key to its spoke identity (preferred — the key,
# not a client-sent env var, then determines the push identity; see
# "Pinning identities to SSH keys" in hub-spoke-setup.md)
schist hub key add hpc --key-file schist_spoke.pub --hub-path ~/git/vault.git
# (legacy alternative: cat ~/.ssh/schist_spoke.pub >> ~/.ssh/authorized_keys)

# On each spoke, add to ~/.ssh/config:
Host schist-hub
    HostName <pi-ip-or-hostname>
    User <pi-username>
    IdentityFile ~/.ssh/schist_spoke
```

Replace `<pi-ip-or-hostname>` and `<pi-username>` with your Pi's actual values. For example, if your Pi is at `192.0.2.10` with user `<pi-user>`:

```
Host schist-hub
    HostName 192.0.2.10
    User <pi-user>
    IdentityFile ~/.ssh/schist_spoke
```

Test it: `ssh schist-hub echo ok` should print `ok` without a password prompt.

> **Pi behind a home NAT?** If a spoke can't reach the Pi directly (typical when the spoke is on a remote network — an HPC cluster, a coffee-shop laptop, etc.), use a NAT-traversed transport. See the [Tailscale transport appendix](#appendix-network-transport-tailscale).

### SCHIST_IDENTITY propagation

> **Pinned keys skip this section for pushes.** If you added the spoke's key
> with `schist hub key add` above, the hub derives the push identity from the
> key itself and ignores the client-sent variable — steps 2 and 3 below are
> unnecessary (and step 3 should eventually be *removed*; `schist doctor
> --hub-path` warns about `AcceptEnv SCHIST_*`). The spoke-side `export` in
> step 1 is still useful for local tooling (`schist sync push` preflight,
> MCP config).

The hub's pre-receive hook reads `SCHIST_IDENTITY` (or `GL_USER`) from the *server-side* environment to validate the push. Because spokes run `git push` over SSH, the var must travel across the connection:

1. **On each spoke**, export the identity in `~/.bashrc` (or wherever your shell sources from on non-interactive SSH invocations):
   ```bash
   export SCHIST_IDENTITY=<spoke-name>   # e.g. hpc, laptop
   ```
2. **On each spoke**, ask SSH to forward the var. Add to the `Host schist-hub` block in `~/.ssh/config`:
   ```
   SendEnv SCHIST_IDENTITY
   ```
3. **On the Pi**, allow sshd to receive it. Append to `/etc/ssh/sshd_config`:
   ```
   AcceptEnv SCHIST_IDENTITY
   ```
   then `sudo systemctl restart ssh`.

Without all three, pushes are rejected with `REJECTED: cannot determine push identity`.

### Optional GitHub mirror

```bash
# On Pi, add GitHub as a push mirror
cd ~/git/vault.git
git remote add github https://github.com/<you>/<vault-repo>.git

# Push to mirror periodically via cron
# Add to crontab (every 15 minutes):
# */15 * * * * cd ~/git/vault.git && git push github --mirror
```

The mirror is read-only from the spokes' perspective. It exists as a backup and for browsing. Spokes never push to or pull from GitHub directly -- the Pi hub is the single source of truth.

### Upgrading an existing hub: root `.gitignore` retrofit (one-time)

Since #309, `schist init --hub` seeds a root `.gitignore` containing
`.schist/`, so the runtime SQLite state (`.schist/schist.db` and its WAL
siblings) is never committed by a broad `git add`. **Hubs seeded before #309
never gain this file automatically** (#362): spoke *clones* are retrofitted by
`schist hooks reinstall` (which writes `.git/info/exclude`, #354), but that is
per-clone — only a tracked root `.gitignore` protects every working copy of
the vault. `schist doctor` warns about this via its `Root .gitignore` check.

To retrofit, commit a root `.gitignore` containing `.schist/`. Per the vault
ACL, root writes require the hub operator's machine identity
(`SCHIST_IDENTITY=pi` for this topology — spokes only have scoped write
grants):

```bash
# On the Pi, in a working clone of the hub (not the bare repo):
printf '.schist/\n' >> .gitignore
git add .gitignore
git commit -m "chore: ignore .schist/ runtime state (pre-#309 hub retrofit)"
SCHIST_IDENTITY=pi git push
```

Spokes pick up the tracked `.gitignore` on their next `schist sync pull`.

> **Upgrade both halves together (#388):** the sync-push ignore guard's
> junk-file allowlist lives in the CLI, and the MCP `sync_status` tool's
> `blocked_by_ignored` field runs the same probe on the MCP side. A new MCP
> server paired with a pre-#388 CLI (or vice versa) makes the two disagree —
> e.g. `sync_status` reports no block while the old CLI guard still
> hard-fails on a `.DS_Store`. Upgrade `schist` (CLI) and rebuild
> `mcp-server/dist/` in the same step so the ignore-guard behavior agrees.

## 3. Hub Setup (Option B -- GitHub)

Skip the Pi hub entirely. Spokes clone directly from:

```
https://github.com/<you>/<vault-repo>.git
# or
git@github.com:<you>/<vault-repo>.git
```

No `schist init --hub` needed. No ACL enforcement. Scope isolation is trust-based -- each spoke's `spoke.yaml` declares its scope, but nothing prevents a rogue push outside it. This is acceptable for a single-user setup where you control all spokes.

To upgrade to Option A later, set up the Pi hub and change each spoke's remote URL. No data migration needed.

## 4. Laptop Spoke Setup

### Prerequisites (Apple Silicon)

```bash
brew install python@3.13 node git
```

### Install schist

```bash
pip install schist
# Or from source: uv pip install --system -e /path/to/schist/cli (or pip install -e ...)
```

### Initialize spoke

For Option A (Pi hub):

```bash
schist init --spoke \
  --hub schist-hub:~/git/vault.git \
  --scope research \
  --identity laptop
```

For Option B (GitHub hub):

```bash
schist init --spoke \
  --hub git@github.com:<you>/<vault-repo>.git \
  --scope research \
  --identity laptop
```

### Configure MCP for Claude Code

```bash
schist --vault ~/vault init --print-mcp-config --format claude --identity laptop
```

Run the printed `claude mcp add` line — Claude Code stores user-scope MCP
servers in `~/.claude.json` and registers them via the CLI. The command
also emits a commented JSON fallback for older CLIs without `mcp add`;
merge that under the `mcpServers` key in `~/.claude.json` if the runnable
form errors with `unknown command: mcp`. The fallback shape is:

```json
{
  "mcpServers": {
    "schist": {
      "command": "node",
      "args": ["/path/to/schist/mcp-server/dist/index.js"],
      "env": {
        "SCHIST_VAULT_PATH": "/Users/<you>/vault",
        "SCHIST_AGENT_ID": "laptop",
        "SCHIST_IDENTITY": "laptop"
      }
    }
  }
}
```

### Verify

```bash
schist doctor --vault ~/vault
```

All checks should pass (green). If `schist doctor` is not yet implemented, verify manually:

```bash
# Can we reach the hub?
git -C ~/vault push --dry-run
# Is SQLite being built?
ls -la ~/vault/.schist/schist.db
```

## 5. HPC Spoke Setup

> **⚠️ Network filesystems: set `SCHIST_NO_WAL=1`.** Since #254, ingest puts
> `schist.db` in WAL journal mode for concurrent-read performance. SQLite's
> WAL mode is **unsafe across hosts** — all processes touching the DB must be
> on the same machine, and HPC home/scratch directories are typically
> NFS/Lustre mounts shared between login and compute nodes (e.g. a SLURM job
> writing notes while a login-node shell queries). On any spoke whose vault
> lives on a network filesystem, add `export SCHIST_NO_WAL=1` next to
> `SCHIST_IDENTITY` in `~/.bashrc` (and in the container `%environment`
> block below) to keep the rollback journal mode instead.
>
> **Already-running NFS/Lustre spokes (upgrading past #254):** export
> `SCHIST_NO_WAL=1` **before your first post-upgrade ingest** (any commit,
> `schist sync pull`, or index rebuild). The journal mode is persisted in the
> DB file's header, so a single ingest without the variable flips
> `schist.db` into WAL mode on disk — and it then stays WAL (unsafe across
> hosts) until the next ingest that runs with the variable set. If an ingest
> already ran without it, set the variable and either re-run any ingest or
> simply delete `.schist/schist.db*` (the index is disposable and rebuilds).
> Note that only "off" values disable it: `SCHIST_NO_WAL=0` / `false` /
> `no` / `off` (or unset) mean WAL stays enabled.

### Option A: uv (recommended)

Most HPC clusters provide Python and Git via environment modules. Use `uv` to install schist into a venv — no root, no containers.

```bash
# Load available modules (adjust names to your cluster)
module load python/3.12 git sqlite 2>/dev/null || true

# Install uv
curl -LsSf https://astral.sh/uv/install.sh | sh
source ~/.bashrc

# Create venv and install schist
uv venv ~/schist-venv
source ~/schist-venv/bin/activate
uv pip install "git+https://github.com/yibeichan/schist.git#subdirectory=cli"
```

If Node.js >= 22 is not available via modules:

```bash
curl -o- https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.3/install.sh | bash
source ~/.bashrc
nvm install 22
```

#### Initialize the spoke

```bash
schist init --spoke \
  --hub schist-hub:~/git/vault.git \
  --scope research \
  --identity hpc
```

#### Verify

```bash
schist doctor --vault ~/vault
```

### Option B: Singularity/Apptainer (fallback)

Use this only if the HPC cluster lacks Python 3.12+ or Node 22+ and you cannot install them.

#### Definition file

Create `schist.def`:

```
Bootstrap: docker
From: node:22-bookworm-slim

%post
    apt-get update && apt-get install -y \
        python3 python3-pip python3-venv git openssh-client
    pip3 install --break-system-packages schist

%environment
    export SCHIST_VAULT_PATH=/data/vault
    export SCHIST_IDENTITY=hpc

%runscript
    exec "$@"
```

Build on the login node (Apptainer needs root to build; use `--remote` or build on a machine where you have root, like the Pi):

```bash
# On Pi or local machine with root:
apptainer build schist-hpc.sif schist.def

# Copy to the HPC cluster:
scp schist-hpc.sif login-node:/scratch/$USER/
```

### SSH key handling on the HPC cluster

Applies to both uv and Singularity setups.

1. **Generate a key on the login node:**
   ```bash
   ssh-keygen -t ed25519 -f ~/.ssh/schist_spoke
   cat ~/.ssh/schist_spoke.pub >> ~/.ssh/authorized_keys  # on Pi
   ```

2. **Add to `~/.ssh/config`:**
   ```
   Host schist-hub
       HostName <pi-ip-or-hostname>
       User <pi-username>
       IdentityFile ~/.ssh/schist_spoke
   ```

3. **Pre-populate known_hosts** (avoids interactive prompts):
   ```bash
   ssh-keyscan <pi-ip-or-hostname> >> ~/.ssh/known_hosts
   ```

### SLURM job wrappers

#### Option A (uv)

```bash
#!/bin/bash
#SBATCH --job-name=schist-note
#SBATCH --time=00:05:00
#SBATCH --output=schist-note-%j.log

source ~/schist-venv/bin/activate
export SCHIST_IDENTITY=hpc

schist add --vault ~/vault \
  --title "Training results $(date +%F)" \
  --body "Loss: $TRAIN_LOSS, Accuracy: $TRAIN_ACC" \
  --dir research
```

#### Option B (Singularity)

```bash
#!/bin/bash
#SBATCH --job-name=schist-note
#SBATCH --time=00:05:00
#SBATCH --output=schist-note-%j.log

export SCHIST_IDENTITY=hpc

apptainer run --bind /scratch/$USER/vault:/data/vault \
              --bind $HOME/.ssh:/root/.ssh:ro \
              schist-hpc.sif \
              schist add --vault /data/vault \
                --title "Training results $(date +%F)" \
                --body "Loss: $TRAIN_LOSS, Accuracy: $TRAIN_ACC" \
                --dir research
```

Submit: `sbatch schist-note.sh`

For a multi-note batch job, write several notes then push once at the end:

```bash
#!/bin/bash
#SBATCH --job-name=schist-batch
#SBATCH --time=00:10:00

source ~/schist-venv/bin/activate  # for uv; remove if using Singularity
export SCHIST_IDENTITY=hpc

for run in /scratch/$USER/runs/*.log; do
    schist add --vault ~/vault \
      --title "Run $(basename $run .log)" \
      --body "$(tail -5 "$run")" \
      --dir research
done

schist sync push --vault ~/vault
```

### Verify (Option B)

```bash
apptainer run --bind /scratch/$USER/vault:/data/vault \
              --bind $HOME/.ssh:/root/.ssh:ro \
              schist-hpc.sif \
              schist doctor --vault /data/vault
```

## 6. How Scope Works

Under the flat `scope_convention`, notes from all spokes land in the same content-axis directories (e.g. `research/`). **Write isolation is enforced by the hub ACL; authorship is recorded in the `source_agent` frontmatter field** automatically set to `SCHIST_IDENTITY` at write time.

- The HPC spoke writes to `research/` (flat; authorship via `source_agent: hpc`)
- The laptop writes to `research/` (flat; authorship via `source_agent: laptop`)
- Both can read the full graph via `search_notes` and `get_context`
- ACL enforcement (Option A): the pre-receive hook on the Pi rejects any push that writes outside the spoke's declared scope

### Example cross-machine workflow

On the HPC cluster, write training results:

```bash
schist add --vault /data/vault --title "Training run 42" \
  --body "Loss: 0.03, Acc: 97.2%" --dir research
```

On the laptop, pull and connect:

```bash
# Pull the HPC spoke's latest notes
schist sync pull

# Write your analysis in the shared scope
schist add --vault ~/vault --title "Analysis of training 42" \
  --body "Convergence looks good" --dir research

# Link your analysis to the HPC training note
schist link --source research/2026-04-24-analysis.md \
  --target research/2026-04-24-training-42.md --type extends

# Push to hub
schist sync push
```

Neither side can modify the other's files. Both see the full graph.

## 7. Cross-verification Checklist

Run these in order after initial setup. All five should pass before declaring the topology operational.

- [ ] **Pi hub reachable**: `git ls-remote schist-hub:~/git/vault.git` returns refs
- [ ] **Laptop spoke healthy**: `schist doctor --vault ~/vault` all green
- [ ] **HPC spoke healthy**: `schist doctor --vault /data/vault` all green (inside container)
- [ ] **Laptop writes, HPC reads**: `schist add` on the laptop, then `schist sync pull` on the HPC spoke -- the note appears
- [ ] **HPC writes, laptop reads**: `schist add` on the HPC spoke, then `schist sync pull` on the laptop -- the note appears

If the cross-write tests fail, check SSH connectivity first (`ssh schist-hub echo ok` from each spoke), then check that `SCHIST_IDENTITY` is set correctly in each environment.

## Appendix: Network transport (Tailscale)

The setup in section 2 assumes the spoke can reach the Pi by IP — fine on a LAN, but not when the Pi is behind home NAT and the spoke is on a remote network (HPC cluster, traveling laptop). This appendix covers a Tailscale-based transport that handles NAT traversal without exposing the Pi to the public internet.

### When you need this

Use Tailscale (or equivalent overlay) if **any** of:

- The Pi is behind a home router with no port-forwarded SSH.
- A spoke runs on a network you don't control (HPC, conference Wi-Fi).
- You don't want to publish the Pi's home IP via DDNS.

If all your spokes are on the same LAN as the Pi, skip this appendix.

### Why Tailscale (vs alternatives)

| Option | Tradeoff |
|---|---|
| **Tailscale** (recommended) | NAT punch-through with DERP fallback. Encrypted. No router config. Free for ~100 nodes. Static binary, runs without root. |
| Port-forward SSH on home router | Simple, but exposes your Pi to public scanners; needs DDNS for IP changes. |
| Cloudflare Tunnel | Works without root on the Pi, but adds an external service in the path; more setup. |
| Plain VPN (WireGuard, OpenVPN) | Lower-level; you manage keys, configs, restart logic. |

### Install on a spoke (no root)

Tailscale ships a static Linux binary tarball; no system packages needed. On the spoke (HPC login node, etc.):

```bash
# Find the latest version, then:
curl -fsSL -o tailscale.tgz \
  https://pkgs.tailscale.com/stable/tailscale_<VERSION>_amd64.tgz
tar -xzf tailscale.tgz
install -m 0755 tailscale_<VERSION>_amd64/tailscale  ~/.local/bin/tailscale
install -m 0755 tailscale_<VERSION>_amd64/tailscaled ~/.local/bin/tailscaled
mkdir -p ~/.tailscale-state
```

(macOS spokes: install via the App Store or `brew install tailscale` — these scenarios don't need the userspace dance.)

### On-demand daemon wrapper (HPC / shared hosts)

On a shared login node, you don't want a persistent VPN daemon. Wrap the SSH ProxyCommand so `tailscaled` starts on first use and stops again when the last connection on that node closes. Login nodes cap the threads each user may run (768 on MIT ORCD), and an idle `tailscaled` holds about 135 of them, so a resident daemon (or several duplicates) can stop `fork` and `srun` from working.

```bash
# ~/.local/bin/schist-tailscale-nc
#!/usr/bin/env bash
# SSH ProxyCommand: start a userspace tailscaled on demand, pipe %h:%p through
# `tailscale nc`, and stop the daemon once the last connection on this node
# closes. GOMAXPROCS=2 keeps both tailscaled and `tailscale nc` small.
STATEDIR="$HOME/.tailscale-state"
SOCKET="$STATEDIR/tailscaled.sock"
LOGFILE="$STATEDIR/tailscaled.log"
LOCK="$STATEDIR/launch.lock"
DAEMON_LOCK="$STATEDIR/daemon.lock"
DAEMON_HOST="$STATEDIR/daemon.host"
TAILSCALED="$HOME/.local/bin/tailscaled"
TAILSCALE="$HOME/.local/bin/tailscale"
export GOMAXPROCS=2

mkdir -p "$STATEDIR"

# Anchored patterns, so shells whose command line merely mentions these paths
# never match.
daemon_running() { pgrep -u "$(id -u)" -f "^$TAILSCALED " >/dev/null; }
nc_running()     { pgrep -u "$(id -u)" -f "^$TAILSCALE --socket=$SOCKET nc " >/dev/null; }
# pgrep and the socket only see this node, but a home directory shared by
# several nodes shares the state too, and two daemons on one state would run
# with the same node key. The daemon holds DAEMON_LOCK for as long as it runs;
# the lock goes when the daemon exits, is killed, or its node is lost.
# flock exits 1 when the lock is held and 64 or more on an error.
# The shared probe never blocks another node's exclusive start.
daemon_elsewhere() {
    daemon_running && return 1
    flock -s -n "$DAEMON_LOCK" true 2>/dev/null
    [ $? -eq 1 ]
}
# `status` succeeds while the backend is still Starting; ready = Running and
# the target ($1: tailnet IP or name) is a known peer. `status` goes first
# because `tailscale ip` blocks when no daemon answers.
ready() {
    "$TAILSCALE" --socket="$SOCKET" status --json 2>/dev/null \
        | grep -q '"BackendState": "Running"' &&
        "$TAILSCALE" --socket="$SOCKET" ip -4 "$1" >/dev/null 2>&1
}
# Plain SIGTERM, not `tailscale down`, which would persist WantRunning=false.
# Wait for the exit so the next start on this node finds DAEMON_LOCK free.
stop_daemon() {
    pkill -TERM -u "$(id -u)" -f "^$TAILSCALED " || return 0
    for _ in $(seq 1 40); do
        daemon_running || return 0
        sleep 0.25
    done
    pkill -KILL -u "$(id -u)" -f "^$TAILSCALED "
}

LOCKED= NC_PID=
cleanup() {
    # Ignore further signals: ssh sends SIGHUP right after a Ctrl-C or kill
    # reaches its process group, and that must not cut the cleanup short.
    trap - EXIT
    trap '' HUP INT TERM
    if [ -n "$NC_PID" ]; then
        kill "$NC_PID" 2>/dev/null
        wait "$NC_PID" 2>/dev/null
    fi
    [ -n "$LOCKED" ] || return   # never reached the start: nothing to stop
    exec 9>"$LOCK"
    flock -w 30 9 || return
    # Last connection on this node gone: stop the daemon.
    nc_running || stop_daemon
}
# Installed before anything starts, so an interrupted start cleans up too.
trap cleanup EXIT
trap 'exit 129' HUP   # ssh sends SIGHUP to the ProxyCommand on exit
trap 'exit 130' INT
trap 'exit 143' TERM

# Up to 15 s for a daemon on another node to stop (its last connection
# closing). Keep this well under 30 s, where the schist MCP server stops a
# sync and the message below would be lost. Wait outside the launch lock,
# which that node needs to stop its daemon, and wait again if another start
# took the state while this one queued for the launch lock.
DEADLINE=$((SECONDS + 15))
while :; do
    while daemon_elsewhere && [ "$SECONDS" -lt "$DEADLINE" ]; do
        sleep 0.25
    done
    # Serialize start and stop so concurrent syncs share one daemon.
    exec 9>"$LOCK"
    flock -w 15 9 || { echo "schist-tailscale-nc: lock timeout" >&2; exit 1; }
    LOCKED=1
    daemon_running && break
    # Starts are serialized, so -w only rides out another node's probe.
    err=$(flock -w 2 "$DAEMON_LOCK" true 2>&1)
    rc=$?
    if [ "$rc" -eq 0 ]; then
        nohup flock -w 2 "$DAEMON_LOCK" "$TAILSCALED" \
            --tun=userspace-networking \
            --statedir="$STATEDIR" \
            --socket="$SOCKET" \
            >"$LOGFILE" 2>&1 </dev/null 9>&- &
        uname -n > "$DAEMON_HOST"
        break
    fi
    if [ "$rc" -ne 1 ]; then
        echo "schist-tailscale-nc: cannot lock $DAEMON_LOCK: $err" >&2
        exit 1
    fi
    LOCKED=
    flock -u 9
    exec 9>&-
    if [ "$SECONDS" -ge "$DEADLINE" ]; then
        echo "schist-tailscale-nc: tailscaled on $(cat "$DAEMON_HOST" 2>/dev/null)" \
             "is using $STATEDIR; run schist-tailscale-down there" >&2
        exit 1
    fi
done
for _ in $(seq 1 60); do
    ready "$1" && break
    sleep 0.25
done
if ! ready "$1"; then
    # cleanup stops the daemon if no other connection uses it.
    echo "schist-tailscale-nc: tailscaled is not Running or $1 is not a known peer" \
         "after 15s; see $LOGFILE" >&2
    exit 1
fi

# Run nc as a child (not exec) so we can clean up after it. Explicit <&0:
# bash would otherwise point a background job's stdin at /dev/null.
"$TAILSCALE" --socket="$SOCKET" nc "$1" "$2" <&0 9>&- &
NC_PID=$!
# Keep the lock until pgrep can see this nc: a closing connection's cleanup
# that ran in between would find no nc and stop the daemon under this one.
for _ in $(seq 1 40); do
    pgrep -u "$(id -u)" -f "^$TAILSCALE --socket=$SOCKET nc " | grep -qx "$NC_PID" && break
    sleep 0.05
done
flock -u 9
exec 9>&-

wait "$NC_PID"
exit $?
```

```bash
# ~/.local/bin/schist-tailscale-down
#!/usr/bin/env bash
# Stop this node's tailscaled and wait for it to exit; its lock on the state
# directory goes with it.
TAILSCALED="$HOME/.local/bin/tailscaled"
pkill -TERM -u "$(id -u)" -f "^$TAILSCALED " || exit 0
for _ in $(seq 1 40); do
    pgrep -u "$(id -u)" -f "^$TAILSCALED " >/dev/null || exit 0
    sleep 0.25
done
pkill -KILL -u "$(id -u)" -f "^$TAILSCALED "
```

`chmod 755` both. `schist-tailscale-down` is for stopping a daemon you started by hand (below) or one left behind by a killed connection. The `--tun=userspace-networking` flag skips the kernel TUN device (no root) and `tailscale nc` pipes the SSH connection through the userspace stack — no listening SOCKS port that other users on a shared host could hijack. The wrapper needs `flock` and `pgrep`, which every Linux distribution ships.

**Shared home directories.** On a cluster, `~/.tailscale-state` is usually on a network filesystem that every node sees, but `pgrep` and the daemon's socket only see the node they run on. The daemon therefore runs under `flock` on `daemon.lock` and holds it for as long as it runs, so only one node at a time can run a daemon on the state; two would share one node key. A connection from another node waits up to 15 s for that daemon's last connection to close, then fails with `tailscaled on <node> is using ...`. The wait is short so that this message reaches you: the MCP server stops a sync after 30 s, and that time also covers starting `schist`, git, and SSH. The lock needs no cleanup: it is released when the daemon exits or is killed, and, on NFSv4, when its node is lost, once the server expires that node's lease.

Any connection through the wrapper holds the lock, not only a sync. A test `ssh`, or an `ssh -N` tunnel that never exits, keeps every other node from the hub until it closes, so give tests and tunnels a time limit (`timeout 60 ssh schist-hub echo ok`). SSH keepalive options do not end such a connection, because it is healthy. `schist doctor` and the MCP `sync_status` tool give up on the hub after 10 s, before the wrapper does, and so do not name the node; `git ls-remote origin` in the vault does.

This relies on file locks that every node sees. Linux NFSv4 clients provide them by default; check with `findmnt -no FSTYPE,OPTIONS -T ~`. Use the wrapper on one node only if the home is not NFS, if the options include `local_lock=flock`, `local_lock=all` or `nolock` (locks stay on one node), or if it is NFSv3, where a crashed node's lock is held until that node reboots. Anything `tailscaled` starts inherits the lock, so a helper process that outlives it keeps the state locked.

When upgrading from an earlier version of this wrapper, run `schist-tailscale-down` once on every node that may still run a daemon: an old daemon holds no lock, so other nodes cannot see it.

The readiness wait matters on a fresh start. Since Tailscale 1.104 the daemon loads a cached netmap from the state directory, and `tailscale status` succeeds before the backend reaches `Running`. A `tailscale nc` started at that moment never connects, and SSH hangs at the banner exchange. Waiting for `Running` plus a known peer removes the hang. `</dev/null` keeps the long-lived daemon from inheriting SSH's proxy pipe as its stdin.

### Authenticate the spoke

The wrapper stops the daemon as soon as its own connection ends, so start the daemon by hand for the login:

```bash
TS=$HOME/.tailscale-state
flock -w 2 $TS/daemon.lock true
rc=$?    # 1: a tailscaled holds the state; 64 or more: flock printed an error
if [ $rc -eq 1 ]; then
  echo "a tailscaled on $(cat $TS/daemon.host) is using $TS;" \
       "stop it with schist-tailscale-down there" >&2
elif [ $rc -eq 0 ]; then
  flock -w 2 $TS/daemon.lock ~/.local/bin/tailscaled --tun=userspace-networking \
    --statedir=$TS --socket=$TS/tailscaled.sock > $TS/tailscaled.log 2>&1 &
  uname -n > $TS/daemon.host
  ~/.local/bin/tailscale --socket=$TS/tailscaled.sock up \
    --hostname=<spoke-name> --shields-up --accept-dns=false
  ~/.local/bin/schist-tailscale-down    # after the login is approved
fi
```

`tailscale up` prints a `https://login.tailscale.com/a/...` URL — open it in a browser logged into the Tailscale account that owns the Pi. After approval, `tailscale status` lists both the spoke and the hub. The login is kept in the state directory, so later connections need no browser step.

Node keys expire after 180 days by default. When the spoke's key expires, every sync fails at the ssh banner (`kex_exchange_identification: Connection closed by remote host`) and `tailscaled.log` reports that the node key has expired. Repeat the login above, and in the Tailscale admin console choose **Disable key expiry** for the spoke's machine so it does not happen again.

`--shields-up` rejects all incoming tailnet connections to this node — appropriate for HPC where the spoke only initiates outbound git pushes/pulls.

### Wire SSH through the proxy

Replace the `Host schist-hub` block in `~/.ssh/config` with:

```
Host schist-hub
    HostName <pi-tailnet-name>      # MagicDNS name or the node's tailnet IP
    User <pi-username>
    IdentityFile ~/.ssh/schist_spoke
    ProxyCommand /home/<you>/.local/bin/schist-tailscale-nc %h %p
    SendEnv SCHIST_IDENTITY
    StrictHostKeyChecking accept-new
```

Verify:

```bash
ssh schist-hub echo ok        # should print "ok"
schist sync push              # should land a commit on the Pi
```

### Connectivity & troubleshooting

- `tailscale ping <pi-name>` shows whether traffic is routed direct (UDP punch-through) or via DERP (Tailscale's relay). HPC clusters often block outbound UDP, so DERP is normal — adds ~30-100ms but otherwise transparent.
- If `ssh schist-hub` hangs: `~/.local/bin/schist-tailscale-down`, then re-run. The wrapper restarts the daemon on next use.
- The daemon normally runs only while a connection is open. A connection killed with SIGKILL can leave it running; `schist-tailscale-down` on that node stops it.
- If connections fail after about 17 s with `tailscaled on <node> is using ...`, a daemon on that node holds the state directory. Close any connection open through the wrapper there. If none is open, run `~/.local/bin/schist-tailscale-down` on that node; if you have no session or job there any more, the lock is released when the daemon or the node goes.
- If every connection fails after about 15 s with `not Running or ... is not a known peer`, the wrapper never saw the hub as a peer. Check that `HostName` matches the hub's tailnet IP or name in `tailscale status`, and that the node's key has not expired (`tailscale status` then says logged out).
- `~/.tailscale-state/tailscaled.log` has the daemon's output if anything fails to start.

### Checking with your HPC operator

User-run VPN tunnels on shared HPC infrastructure can violate AUPs. Before installing on a managed cluster, confirm the practice is permitted — even though userspace mode requires no root and runs only when invoked. Outbound-only sync (which this setup is) is lower-profile than persistent inbound services.
