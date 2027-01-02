# Getting Started

Linear setup guide. Each stage ends with `schist doctor` verification.

## Requirements

| Dependency | Minimum |
|-----------|---------|
| Python    | >=3.12  |
| Node.js   | >=22    |
| npm       | >=11.11 (only to build `mcp-server/` from source; Node 22 bundles npm 10) |
| Git       | >=2.30  |
| SQLite    | >=3.39 (with FTS5) |

---

## Stage 1: Install prerequisites

### Linux (Debian/Ubuntu)

```bash
sudo apt update
sudo apt install -y python3 python3-pip git sqlite3

# Node.js 22+ via NodeSource
curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
sudo apt install -y nodejs
```

Or via nvm:

```bash
curl -o- https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.3/install.sh | bash
source ~/.bashrc
nvm install 22
```

### macOS (Homebrew)

```bash
brew install python@3.13 node git sqlite
```

### HPC (uv)

Most HPC clusters provide Python and Git via modules. Use `uv` to install schist without root or containers:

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

If Node.js >= 22 is not available via modules, install with nvm:

```bash
curl -o- https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.3/install.sh | bash
source ~/.bashrc
nvm install 22
```

If neither Python 3.12+ nor Node 22+ is available, use the Singularity fallback (see below).

### Verify Stage 1

```bash
python3 --version   # expect 3.12+
node --version      # expect v22+
git --version       # expect 2.30+
sqlite3 --version   # expect 3.39+
```

---

## Stage 2: Install schist

### Option A: Published packages (stable release)

```bash
pip install schist
npm install -g @schist/mcp-server
```

> **Note:** `pip install schist` installs the latest published release.
> For unreleased changes on `main`, install directly from git:
> ```bash
> pip install "git+https://github.com/yibeichan/schist.git#subdirectory=cli"
> ```
> Or from a local clone (see Option B below).

### Option B: From source (latest development)

schist recommends [uv](https://docs.astral.sh/uv/) for source installs — faster
than pip and reproducible via the checked-in `cli/uv.lock`. pip still works as
a fallback.

```bash
git clone https://github.com/yibeichan/schist.git
cd schist

uv pip install --system -e ./cli   # or:  pip install -e ./cli
npm install -g npm@latest           # mcp-server/ needs npm >= 11.11; Node 22 bundles npm 10
cd mcp-server && npm install && npm run build && cd ..
```

### Verify Stage 2

```bash
schist --help
schist-ingest --help
command -v node
```

---

## Stage 3: Create vault + configure MCP

### Initialize vault

```bash
schist init ~/my-vault --name my-vault --identity local
```

Keep the vault out of folders that a sync client manages (iCloud Drive, Dropbox, OneDrive, Google Drive, Box, Nextcloud, Syncthing and the like): those clients rewrite files under `.git` and leave conflict copies, which corrupts the repository. Use the hub-and-spoke setup to share a vault between machines. `schist doctor` FAILs its "Vault location" check for a vault in the folder such a client uses by default; it cannot recognize a sync folder you created elsewhere or gave another name. On macOS, `~/Documents` and `~/Desktop` count too when iCloud's "Desktop & Documents Folders" setting is on; doctor cannot read that setting, so it WARNs for a vault there.

This creates:
- Git repo at `~/my-vault` with `vault.yaml`, `notes/`, `concepts/`, `papers/`
- Post-commit hook that rebuilds SQLite on every commit
- Pre-commit hook that rejects staged secrets

Set the environment variable (add to shell profile):

```bash
export SCHIST_VAULT_PATH=~/my-vault
```

### Generate MCP server config

```bash
schist --vault ~/my-vault init --print-mcp-config --format claude --identity local
```

This prints a runnable `claude mcp add` command — paste-and-run to register
schist as a user-scope MCP server (stored in `~/.claude.json`). It also emits
a commented-out JSON fallback below the command for older Claude Code CLIs
that predate `mcp add` / `--scope`; in that case, uncomment the block and
hand-merge it under the `mcpServers` key in `~/.claude.json`.

**Claude Desktop** (macOS) — uses a different config file; merge the
commented JSON under `mcpServers` in:
```
~/Library/Application Support/Claude/claude_desktop_config.json
```

**Claude Desktop** (Linux):
```
~/.config/claude/config.json
```

**Cursor**:
```
<project>/.cursor/mcp.json
```

For Cursor format, use `--format cursor`:
```bash
schist --vault ~/my-vault init --print-mcp-config --format cursor --identity local
```

**OpenCode**:
```
~/.config/opencode/opencode.json
```

For OpenCode format, use `--format opencode`:
```bash
schist --vault ~/my-vault init --print-mcp-config --format opencode --identity local
```

This prints a runnable `opencode mcp add --global` command (writing the V2
`mcp.servers` shape) plus a commented JSON fallback to hand-merge under
`mcp.servers` in `~/.config/opencode/opencode.json`.

`--print-mcp-config` finds the server in a source checkout, or else where
`npm install -g @schist/mcp-server` put it. If it finds neither, specify the
path explicitly, for example for the npm install:
```bash
schist --vault ~/my-vault init --print-mcp-config \
  --mcp-server-path "$(npm root -g)/@schist/mcp-server/dist/index.js"
```
or for a source checkout, `/path/to/schist/mcp-server/dist/index.js`.

### Verify Stage 3

```bash
schist doctor --vault ~/my-vault
```

Expected: all checks PASS (except possibly MCP until config is pasted and client restarted).

---

## Stage 4: Verify end-to-end

```bash
# Full health check
schist doctor --vault ~/my-vault

# Create a note (triggers post-commit hook -> SQLite rebuild)
schist add --vault ~/my-vault --title "Test note" --body "Hello, knowledge graph."

# Search it back
schist search --vault ~/my-vault "test"

# View vault summary
schist context --vault ~/my-vault --depth minimal

# Connect from MCP: call get_context to see the vault, then call any read/write tool directly
```

All four commands should return without error. `schist doctor` should show PASS for every check.

---

## Troubleshooting

### 1. `SCHIST_VAULT_PATH not set`

```bash
export SCHIST_VAULT_PATH=/path/to/vault
```

Add to `~/.bashrc` or `~/.zshrc` for persistence.

### 2. `schist-ingest: command not found`

```bash
uv pip install --system -e ./cli   # from source (or: pip install -e ./cli)
# or, for end users:
pip install schist                 # published
```

Verify: `which schist-ingest`. If installed but not found, check that pip's bin directory is on `$PATH`.

### 3. `Node.js not found`

```bash
which node || echo "install Node.js 22+"
```

If installed via nvm, make sure `nvm use default` runs in your shell profile.

### 4. `SQLite DB not found`

The post-commit hook should rebuild it automatically. If the hook hasn't fired:

```bash
schist-ingest --vault ~/my-vault --db ~/my-vault/.schist/schist.db
```

Or trigger a dummy commit:

```bash
cd ~/my-vault && git commit --allow-empty -m "trigger ingest"
```

### 5. `Post-commit hook not installed` / `not executable`

Reinstall the hooks in place — re-running `schist init` on an existing vault is
not supported, but there is a dedicated command:

```bash
schist --vault ~/my-vault hooks reinstall
```

`doctor` reports two distinct failures here, and they need different fixes:

- **`not installed`** — the file is absent. Reinstall as above.
- **`installed but not executable — git skips it silently`** — the file is
  there but git will not run it, so nothing happens and nothing complains.
  `chmod +x` the path named in the message. This matters most for
  `pre-commit`, which is the staged-secret scanner: without the execute bit
  `git commit` stops scanning and says nothing.

`doctor` checks the directory where Git runs hooks. If `core.hooksPath`
redirects Git elsewhere, `schist init` and `schist init-spoke` install the
hooks in the new vault's own `.git/hooks/` and print a warning. To use those
hooks in a newly initialized vault, override the redirect in its local config.

```bash
git -C ~/my-vault config --local core.hooksPath .git/hooks
```

For an existing vault, `hooks reinstall` accepts a directory inside the
vault or the repository's own Git hooks directory. Integrate the schist
hooks manually if other repositories use the external directory.

### 6. `MCP server fails to start`

Checklist:
- `schist.yaml` exists in vault root (created by `schist init`)
- `SCHIST_VAULT_PATH` in the MCP config is an absolute path
- `mcp-server/dist/index.js` exists at the path in the config
- Node.js >=22 is on the PATH that launches the MCP server

### 7. `better-sqlite3` does not load or build

The npm package of better-sqlite3 v13 ships prebuilt binaries for
`darwin-arm64`, `darwin-x64`, `linux-arm64`, `linux-x64`, `linuxmusl-arm64`,
`linuxmusl-x64`, `win32-arm64` and `win32-x64` **inside the tarball**, so a
normal install does not invoke a compiler. A binary can still fail to load on a
system older than the one it was built for. The `linux-x64` one needs glibc 2.34
and `GLIBCXX_3.4.29`; RHEL 8 and its rebuilds have glibc 2.28.

The MCP server still starts, and each call that reads the database fails.
`schist doctor` reports this as "MCP native module" and names the fix.

Two things that look like this failure but are not:

- `npm warn allow-scripts better-sqlite3@13.x (install: node-gyp rebuild)` is
  inert. npm synthesizes that line from the presence of `binding.gyp`, but
  `gypfile: false` means it is never run.
- `EBADENGINE` naming `node: >=22` is a Node version problem, not a build
  problem — see the requirements table at the top of this page.

To build from source, on such a system or one with no bundled binary, you need
a C++20 compiler and Python 3.8 or newer. On Debian or macOS:

```bash
sudo apt install -y build-essential python3     # Debian
xcode-select --install                           # macOS
cd /path/to/mcp-server/node_modules/better-sqlite3
npm run build-release
```

On RHEL 8 and its rebuilds, with `gcc-toolset-13` and
[uv](https://docs.astral.sh/uv/) installed (`uv` supplies a Python that is new
enough; the system `python3` is not):

```bash
cd /path/to/mcp-server/node_modules/better-sqlite3
uv python install 3.12
scl enable gcc-toolset-13 'env -u CC -u CXX npm_config_python="$(uv python find 3.12)" npm run build-release'
```

`npm rebuild better-sqlite3` does not compile anything, because the package
declares `gypfile: false`. A compiled binary in `build/Release/` is loaded in
place of the bundled one.

The binary must load with the libraries the MCP client's environment provides.
A compiler installed elsewhere (an environment module, Spack, or conda) links
against its own newer `libstdc++`, so keep `CC` and `CXX` from pointing at it,
or set `LD_LIBRARY_PATH` to that library's directory in the environment
variables of the MCP entry. `g++ -print-file-name=libstdc++.so.6` names the
file.

If building from source is not an option, use the Singularity fallback:

```singularity
Bootstrap: docker
From: python:3.12-slim

%post
    apt-get update && apt-get install -y --no-install-recommends \
        git sqlite3 curl ca-certificates && \
    curl -fsSL https://deb.nodesource.com/setup_22.x | bash - && \
    apt-get install -y nodejs && \
    apt-get clean && rm -rf /var/lib/apt/lists/*
    pip install --no-cache-dir schist

%environment
    export SCHIST_VAULT_PATH=/vault
    export PATH=/usr/local/bin:$PATH

%runscript
    exec "$@"
```

Build with `singularity build schist.sif schist.def`.

### 8. `Hub unreachable from spoke`

```bash
# Verify SSH connectivity
ssh -T git@<hub-host>

# Verify the hub URL
git ls-remote <hub-url>

# Check spoke config
cat ~/my-vault/.schist/spoke.yaml
```

Common causes: SSH key not loaded, hub URL wrong, or firewall blocking the connection.

### 9. `Vault access: MCP servers other than schist can read the vault`

A server whose command, arguments or environment name the vault, a folder inside it, or a folder that contains it (for example a filesystem server rooted at `~`) reads notes directly, without schist's scope and ACL checks. `schist doctor` reads the servers each client would start:

- Claude Code: user and local scope in `~/.claude.json` (or `$CLAUDE_CONFIG_DIR/.claude.json`), and project scope in `.mcp.json` in the project folder and every folder above it, leaving out servers listed in `disabledMcpjsonServers` (in `~/.claude.json`, the user settings in `~/.claude` or `$CLAUDE_CONFIG_DIR`, or the project's `.claude/settings.json` and `settings.local.json`);
- Codex: `${CODEX_HOME:-~/.codex}/config.toml`, and `.codex/config.toml` in projects with `trust_level = "trusted"`, leaving out servers with `enabled = false`; variables named in `env_vars` are read from the environment;
- Cursor: `~/.cursor/mcp.json`, and `.cursor/mcp.json` in the vault and every project Claude Code lists (Cursor keeps no project list doctor can read);
- OpenCode global settings under `$XDG_CONFIG_HOME/opencode/` (default `~/.config/opencode/`). Doctor merges `config.json`, `opencode.json`, and `opencode.jsonc` in that order. Each accepts comments and trailing commas. The audit skips disabled servers. It reports FAIL for a configured vault path, including one supplied by `{env:NAME}` or expanded by a shell command. It reports WARN for an unresolved value, a `{file:path}` reference, or a path that would reach the vault only if the child process expanded its own dollar variables. Project-level OpenCode configuration is outside this check;
- Claude Desktop and Claude Science configs.

Projects are the vault, every project Claude Code lists, and every project Codex trusts. Paths are found inside longer strings too (`--root=<path>`, `src=<path>,dst=...`, `-v <path>:/data`, quoted words in a shell script, `file://` URLs), after expanding the variables these clients expand (`${HOME}`, `${VAR:-default}`, `${env:NAME}`, `${userHome}`, `${workspaceFolder}`, and `$NAME` in a shell command's script); a variable that is not set where doctor runs is taken from the server's own `env` block. A folder a shell script changes into (`cd ~`) counts like any other path it names. `/` on its own counts as a folder that contains the vault, even where it is a URL path such as `--sse-path=/`; allow such a server by name. Relative paths (`.`, `./x`, `../x`, and `notes/x` when it exists) count against the server's `cwd` or its project folder, and so does a bare name such as `notes` when it is a positional argument that exists there; the folder a server starts in does not count by itself. Environment variables such as `HOME` and `TMPDIR` count only when they point into the vault. The result names each server and field, never the value.

The check WARNs when it cannot decide: a config file it cannot parse, a variable that is not set in the shell running `doctor` (in arguments, or in an environment variable whose name suggests a path), a `./` path with no known start folder, or a malformed allowlist. It cannot see a folder given to a server some other way, such as through the MCP roots a client offers or a Claude Desktop extension's own settings, and servers reached by URL have no local paths to check; the PASS message names those.

The schist server itself is recognized by what it runs, whatever its entry is called: the `@schist/mcp-server` npm package, or a script whose `package.json` names that package, also when a launcher such as `/usr/bin/env` or `singularity exec <image>` runs it. Only when that cannot be told (a wrapper script, or a build missing from this machine) does the entry's name decide: `schist`, `schist-<name>` or `schist <name>`, with `SCHIST_VAULT_PATH` in its environment or a `mcp-server/dist/index.js` script.

Remove the vault path, or the folder that contains it, from that server. If a server should read the vault, list it by name in `.schist/vault-access.yaml` in the vault, quoting names YAML would read as something else (`'on'`, `'007'`):

```yaml
allowed_mcp_servers: [obsidian]
```

The check then passes and names the allowed servers. The file is per machine: `.schist/` is not tracked or synced, so list the server on each machine where it should read the vault. A missing file allows nothing; a file the check cannot read or parse also allows nothing and makes it WARN.
