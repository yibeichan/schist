# AGENTS.md

This file provides guidance to AI coding agents when working with code in this
repository.

## Required Agent Workflow

Agents must use the same contribution workflow expected of human contributors:

1. Create a branch from `main` before making commits:
   `git checkout -b <agent-name>/<short-description>`
2. Make clear, focused commits on that branch.
3. Run the relevant tests before pushing.
4. Push the branch, not `main`.
5. Open a pull request against `main`.
6. Wait for CI and review before merge.

Never push directly to `main`, even when the user says to "keep going" or grants
general permission to continue work. Continuing work means continuing on a
branch and opening PRs. Direct pushes to `main` require an explicit,
turn-local instruction naming the direct push to `main`.

Do not bypass branch protection or required checks as part of normal agent work.
If a change has already landed directly on `main` by mistake, do not rewrite
history or force-push. Stop, report the mistake, and ask whether to remediate
with a revert PR plus a normal replacement PR.

## What is schist

Agent-first knowledge graph. Git is truth, SQLite is query, humans just watch. AI agents write markdown+YAML frontmatter into a git vault; SQLite is rebuilt on every commit as a disposable query layer; a static D3.js viewer gives humans read-only access.

## Build & Test Commands

### MCP Server (TypeScript, in `mcp-server/`)
```bash
# npm >= 11.11 required (devEngines); Node 22 bundles npm 10: npm install -g npm@latest
cd mcp-server && npm install        # install deps
npm run build                        # compile TS → dist/
npm run dev                          # watch mode
npm test                             # jest (ESM mode)
npm test -- --testPathPatterns=<pattern>  # run a single test file (Jest 30+)
```

### CLI (Python, in `cli/`)
schist uses [uv](https://docs.astral.sh/uv/) as its recommended Python
package manager — faster installs + reproducible builds via `cli/uv.lock`.
pip still works as a fallback for users without uv.
```bash
uv pip install --system -e ./cli     # editable install (uv-fast path)
# or:  pip install -e ./cli          # pip fallback
python -m pytest cli/tests/          # run all tests
python -m pytest cli/tests/test_acl.py  # single test file
python -m pytest cli/tests/test_acl.py::test_name -v  # single test
```

For one-shot test runs without modifying the active env, use:
```bash
cd cli && uv run --with pytest --with . python -m pytest tests/
```

### Ingestion (Python, packaged with CLI)
The ingester ships as part of the `schist` package and is exposed as the
`schist-ingest` console script (registered in `cli/pyproject.toml`).
```bash
uv pip install --system -e ./cli                       # provides schist-ingest
schist-ingest --vault <path> --db <path>               # rebuild SQLite from markdown
```

### Viewer
The builder and its page ship in the CLI package (`cli/schist/viewer/`), so
they work from a wheel install as well as a checkout.
```bash
schist --vault <path> build --out <dir>          # default out: <vault>/.schist/data/
python -m schist.viewer.build --db <path> --out <dir>   # same site from a given DB
```
`viewer/build.py` remains as a shim for the second form. The site holds the full
text of every note in the index, whatever its scope, so treat it as vault content.
To view it, serve the directory on the loopback interface only
(`python -m http.server --bind 127.0.0.1 -d <dir>`); without `--bind`,
`http.server` listens on every interface. Other users of a shared host can still
reach 127.0.0.1, so on a shared login node forward the port over SSH from a host
you do not share instead.

`schist serve` (`cli/schist/viewer/serve.py`) does that and adds a small API on
the same port: `/api/status` and `/api/rebuild` (on a spoke a pull from the hub
first, unless `--no-pull`; then a staged rebuild, single-flight,
cooldown), `/api/agent/*` (a local Ollama tool-calling agent, `agent.py`, whose
read tools open the index with SQLite `mode=ro`) and `/api/proposals/*`
(`proposals.py`: the agent's only write path is filing a proposal under
`<vault>/.schist/proposals/`; approving one runs `schist add` / `schist link`,
and on a spoke a proposal must target a path the spoke's identity can write
under `vault.yaml`, checked at filing and again at approval. A rejection can
keep its reason as a standard: a note tagged `standard` and
`applies-to:<directory>`, written by `schist add` directly in that directory after
the same scope check (only a note in the directory itself counts).
The agent reads a directory's standards with `get_standards`, and a proposal
that does not list every one in `checked_standards` is refused; the agent
cannot create or edit a standard: `propose_note` refuses the `standard` and
`applies-to:*` tags, and `propose_link` refuses a standard as its source, and approval checks both again). A site is stale
when the vault moved past its build or when other viewer code built it
(`.schist/viewer-built-version`, a hash of `build.py` + `index.html`); the
server rebuilds such a site at startup and the `if_changed` timer does not
skip it.
Every request needs the access token in `<vault>/.schist/serve-token` (a
cookie set by opening the printed `/?token=` URL, or an `X-Schist-Token`
header): other users of a shared host can reach 127.0.0.1, so binding to it
keeps out only other hosts. Every request must also carry a loopback `Host`,
and every POST an `X-Schist-Rebuild` or `X-Schist-Agent: 1` header, so other
sites in the browser cannot drive it.

## Architecture

Three-layer design: **Agent Layer** (MCP clients, CLI) → **MCP Server** (tool router) → **Storage** (git vault + SQLite).

### Data flow
1. Agent calls MCP tool (e.g. `create_note`) → MCP server writes markdown file + git commit (serialized via async-mutex)
2. Post-commit hook → invokes `schist-ingest` (or `$SCHIST_INGEST_SCRIPT`) to rebuild SQLite from all markdown files
3. Read tools (`search_notes`, `query_graph`) query SQLite directly (read-only)
4. CI/viewer build: SQLite → `graph.json` + `search-index.json` → static site

### Hub & spoke (multi-machine)

When the vault is a spoke (has `.schist/spoke.yaml`), the MCP server adds two
behaviors on top of the data flow above:

- **Auto-push after writes:** `create_note` and `add_connection` fire a
  detached `python3 -m schist sync push` after the local commit. That push's
  own errors are logged but never block the write that triggered it.
- **The NEXT write can be blocked, separately:** before any write, a gate
  checks whether a PRIOR push already failed and left `.schist/last-sync-
  error`. An unreachable hub (`transport`/`timeout`) only warns, for a grace
  period (default 24h); everything else — the hub refusing the content, an
  unrebased divergence, an unparseable sentinel — blocks with `SYNC_DIRTY`
  until `sync_retry` clears it. Full taxonomy, the sentinel's on-disk format,
  and why classification order matters: `docs/sync-error-taxonomy.md`.
- **Auto-pull before `get_context`:** bounded by a 5s timeout; falls through
  silently on failure so a flaky hub never stalls reads. Other read tools
  (`search_notes`, `query_graph`, `list_concepts`) do NOT auto-pull — agents
  call `get_context` at session start to refresh.
- **Default scope_convention is `flat`:** authorship of a note is recorded in the auto-filled `source_agent` frontmatter, not in directory placement. Notes live in content-axis directories (`research/`, `decisions/`, `ops/`, `projects/`, `notes/`, `papers/`, `concepts/`, `logs/`) regardless of which spoke wrote them. `scope_convention: subdirectory` and `multi-vault` remain supported for existing deployments.

The hub is a bare git repo with a pre-receive hook that enforces vault.yaml
ACLs. Create one with `schist init --hub --hub-path /path --name X
--participant a --participant b`. Full setup: `docs/hub-spoke-setup.md`.

### Key invariants
- **Git is canonical** — SQLite is derived and disposable, rebuilt from scratch each ingest
- **Append-only** — no deletes or in-place edits via MCP/CLI; to revise, create a new note with `contradicts:`/`extends:` connection
- **Serialized writes** — `git-writer.ts` uses async-mutex (10s timeout) to prevent concurrent git conflicts
- **SELECT-only SQL** — `query_graph` tool rejects mutations

### Component map
| Component | Language | Entry point | Role |
|-----------|----------|-------------|------|
| MCP Server | TypeScript | `mcp-server/src/index.ts` | Primary agent interface, tool router |
| Git Writer | TypeScript | `mcp-server/src/git-writer.ts` | Mutex-serialized git commits |
| SQLite Reader | TypeScript | `mcp-server/src/sqlite-reader.ts` | Read-only FTS5 queries |
| CLI | Python | `cli/schist/__main__.py` | Agent fallback + human CLI |
| ACL Parser | Python | `cli/schist/acl.py` | vault.yaml scope resolution, rate limits |
| Ingestion | Python | `cli/schist/ingest.py` (entry: `schist-ingest`) | Markdown → SQLite rebuild |
| Viewer | Python+JS | `cli/schist/viewer/build.py` (entry: `schist build`), `cli/schist/viewer/index.html` | Static D3.js graph + lunr.js search |

### Schema
- **Document notes** (`notes/`, `papers/`): `YYYY-MM-DD-slug.md` with YAML frontmatter (title, date, tags, status, concepts, related) and optional `## Connections` section
- **Concept nodes** (`concepts/`): `slug.md` — stable reference nodes, no date/status/connections
- **Connection types**: extends, contradicts, supports, replicates, applies-method-of, reinterprets, related
- Full spec: `schema/SCHEMA.md`, vault config spec: `schema/vault-yaml.md`

### SQLite tables
Vault DB (`<vault>/.schist/schist.db`): `docs`, `concepts`, `edges`, `docs_fts` (FTS5), `concept_aliases` — defined in `cli/schist/schema.sql` (shipped as package data). `docs`/`concepts`/`edges`/`docs_fts` are dropped and rebuilt on every ingest from markdown. `concept_aliases` uses `CREATE TABLE IF NOT EXISTS` and survives rebuilds. A rebuild (schema, rows and version stamp) is one transaction on the live file, so readers keep the previous index until it commits.

Memory DB (`~/.schist/memory/agent-state.db` by default — an existing pre-#565 `~/.openclaw/memory/agent-state.db` is still read until migrated; or `SCHIST_MEMORY_DB`): `agent_memory`, `agent_memory_fts`, `agent_state` — schema inlined in `mcp-server/src/sqlite-reader.ts` as `MEMORY_SCHEMA`. Separate file from the vault DB, never touched by ingestion.

## Git Hooks
- **post-commit** — triggers SQLite ingestion
- **pre-commit** — rejects secrets/API keys in staged files
- **pre-receive** — server-side validation (ACLs, rate limits, schema)

## Requirements
- Node.js >= 22, Python >= 3.12, Git >= 2.30
- SQLite >= 3.24 with FTS5, in the library that Python's `sqlite3` module loads (the CLI and ingest); `schist serve` also needs the JSON functions. The MCP server uses the SQLite bundled with `better-sqlite3`, not the system library
- npm >= 11.11 for any npm command in `mcp-server/` (enforced through `devEngines`)

## Environment
- `SCHIST_VAULT_PATH` — path to the vault directory (required by MCP server)
