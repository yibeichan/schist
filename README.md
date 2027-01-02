# schist

**Agent-first knowledge graph. Git is truth, SQLite is query, humans just watch.**

Your AI agents write code, run ops, do research. But between sessions, they forget everything. Chat history isn't memory. Vector databases aren't knowledge. You need structure — notes, concepts, connections — that agents can write to and read from, across projects, across machines, across time.

**schist** is that structure. A markdown-native knowledge graph where agents are the primary writers. Content lives in git (versioned, branched, merged). SQLite gives you instant search and graph queries. A static web viewer lets humans see what agents know.

No vendor lock-in. No cloud dependency. No server needed on a single machine. Just files.

## Why schist

If you're using AI agents for real work, you've hit these problems:

- **Agents repeat research** they did last session because context windows don't persist
- **Decisions get lost** — that architecture choice from Tuesday? Gone.
- **Lessons are either trapped or everywhere** — what your ops agent learned never reaches your coding agent, or every agent sees everything with no say in what crosses over
- **Tool output isn't knowledge** — logs, search results, and transcripts aren't structured

schist gives agents a persistent, queryable knowledge base that survives session restarts, and lets you decide what moves between projects and machines:

- **Agent memory is shared across projects by default**, can be scoped to a project with tags, or kept separate per project with its own database
- **Each spoke writes only where you allow it** — the hub rejects pushes outside that spoke's write scopes
- **Agents that only propose wait for a human** — the local viewer agent files proposals, and nothing the agent proposes is written until you approve it. A rejection's reason can be saved as a standard, and every later proposal into that directory must name it

Read access is not gated: every spoke and MCP client can read the whole vault. See [SECURITY.md](./SECURITY.md).

## 30-Second Demo

```bash
# Install
pip install schist
npm install -g @schist/mcp-server
# These install the latest published release. For changes on main, install from
# git: pip install "git+https://github.com/yibeichan/schist.git#subdirectory=cli"
# (and build the MCP server from source; see docs/getting-started.md)

# Create a vault
schist init ~/vaults/my-project --name my-project --identity local

# Verify everything works
schist doctor --vault ~/vaults/my-project

# Add a note (you or your agent)
schist add --vault ~/vaults/my-project \
  --title "Why we chose SQLite over Postgres" \
  --tags architecture,decision \
  --body "SQLite is file-based, zero-config, and fast enough for our read patterns."

# Search it
schist search --vault ~/vaults/my-project "sqlite"
```

Then plug it into your agent with one command:

```bash
schist --vault ~/vaults/my-project init --print-mcp-config --identity local
```

Your agent now has `search_notes`, `create_note`, `get_context`, and more — persistent knowledge across every session.
The MCP server also advertises usage instructions to compatible clients, telling agents to prefer the indexed schist tools (`search_notes`, `search_memory`, `query_graph`, `get_context`) over filesystem grep/find for vault content and to persist new knowledge through `create_note` or `add_memory`.

`schist doctor` reports atomic-write temporary files at least one hour old in
`.schist/tmp/`. Age alone cannot establish whether another machine still uses
a file. To remove the reported files, stop every vault writer on every host,
keep them stopped, and run `schist --vault <vault> cleanup-temps --writers-stopped`.
The command checks file type, name and age again before removal.


## What It Looks Like

Notes are markdown + YAML frontmatter:

```markdown
---
title: Why we chose SQLite over Postgres
date: 2026-05-17
tags: [architecture, decision]
status: final
connections:
  - target: concepts/sqlite
    type: supports
---

SQLite is file-based, zero-config, and fast enough for our read patterns...
```

The static viewer renders a D3.js force graph of your knowledge:

```
   [SQLite] ──supports──▶ [Why we chose SQLite]
       │                        │
   extends                    supports
       │                        │
       ▼                        ▼
   [Database] ────────▶ [Architecture Decisions]
```

## How It's Different

| | schist | Obsidian | Notion | Raw markdown |
|--|--------|----------|--------|-------------|
| **Primary writer** | AI agents | Humans | Humans | Anyone |
| **Version control** | Git (built-in) | Manual sync | Cloud | Manual |
| **Query engine** | SQLite + FTS5 | Plugin-based | API | grep |
| **Multi-machine sync** | Hub + spoke (git) | Sync service | Cloud | Manual |
| **Agent interface** | MCP + CLI | None | API | None |
| **Offline** | Fully | Mostly | No | Yes |
| **Vendor lock-in** | None (it's files) | Vault format | Proprietary | None |

For a deeper positioning guide, see [schist vs alternatives](./docs/comparison.md).

## Multi-Machine (Hub & Spokes)

A single laptop works. The real power comes when multiple machines share one knowledge graph — Claude on your laptop, an agent on an HPC cluster, a Raspberry Pi running ops, all writing into the same vault.

```
               ┌─────────────┐
               │  Hub (bare) │
               │  vault.git  │
               │  pre-receive│
               └──────┬──────┘
                      │
         ┌────────────┼────────────┐
         │            │            │
    ┌────▼────┐  ┌────▼────┐  ┌────▼────┐
    │ laptop  │  │   HPC   │  │   Pi    │
    │ spoke   │  │  spoke  │  │  spoke  │
    └─────────┘  └─────────┘  └─────────┘
```

Each spoke commits locally and pushes to the hub. The hub's pre-receive hook enforces ACLs — agents can only write within their declared scope. Setup guide: [`docs/hub-spoke-setup.md`](./docs/hub-spoke-setup.md).

## Agent Integration

schist speaks [MCP](https://modelcontextprotocol.io/) — works with any MCP-compatible agent.

### Claude Code

```bash
schist --vault /path/to/vault init --print-mcp-config --format claude --identity local
# Run the printed `claude mcp add` command
```

`--print-mcp-config` finds the server in a source checkout, or else where
`npm install -g @schist/mcp-server` put it
(`$(npm root -g)/@schist/mcp-server/dist/index.js`); pass `--mcp-server-path`
for any other location. The examples below use a checkout's path.

### Cursor

Add to `.cursor/mcp.json`:

```json
{
  "mcpServers": {
    "schist": {
      "command": "node",
      "args": ["./schist/mcp-server/dist/index.js"],
      "env": { "SCHIST_VAULT_PATH": "./vault" }
    }
  }
}
```

### Any MCP Client

```json
{
  "mcpServers": {
    "schist": {
      "command": "node",
      "args": ["/path/to/schist/mcp-server/dist/index.js"],
      "env": { "SCHIST_VAULT_PATH": "/path/to/vault" }
    }
  }
}
```

### Session Start Hook

Add to your system prompt or session init:

```
On session start, run: schist context --vault /path/to/vault
```

This gives the agent a snapshot of graph stats, recent notes, and hot concepts. Agents connected over MCP can call `get_context` for the same snapshot.

## MCP Tools

| Tool | Description |
|------|-------------|
| `search_notes` | Full-text search across all notes |
| `get_note` | Get a note with full content and connections |
| `create_note` | Create a new note (auto-commits to git) |
| `create_concept` | Create a stable concept node (auto-commits to git) |
| `update_note` | Update a note's body and/or frontmatter (auto-commits) |
| `delete_note` | Delete a note via git rm; refuses on inbound edges unless `cascade` |
| `add_connection` | Add a typed edge from a document to another document or concept |
| `add_concept_alias` | Mark a concept as a duplicate of a canonical concept |
| `list_concepts` | List all concept nodes |
| `query_graph` | Run read-only SQL against the graph database |
| `compose_brief` | Compose a context-rich markdown brief for external filing |
| `get_context` | Dump graph context for agent session init |
| `search_memory` | Search cross-project agent memory |
| `add_memory` | Add a memory entry (decision, lesson, blocker, etc.) |
| `get_agent_state` | Get a keyed agent state value |
| `set_agent_state` | Set a keyed agent state value (key prefix must match the owner) |
| `delete_agent_state` | Delete a keyed agent state value |
| `sync_status` | Report spoke/hub sync state: ahead/behind counts, clean tree, last sync error |
| `sync_retry` | Retry spoke-to-hub sync (push only, or pull with rebase then push) |

## CLI Commands

| Command | Description |
|---------|-------------|
| `schist init` | Create a new vault (standalone, hub, or spoke) |
| `schist doctor` | Verify setup health |
| `schist add` | Create a new note |
| `schist add-concept` | Create a stable concept node |
| `schist link` | Add a connection from a document to another document or concept |
| `schist search` | Full-text search |
| `schist query` | Raw SQL query |
| `schist build` | Build the static viewer site from the SQLite index. Warn if indexed sources may differ. Pass `--require-fresh` to stop before writing output when verification fails. |
| `schist serve` | Serve the viewer on 127.0.0.1 with a rebuild button, a local read-only agent (Ollama) and its proposal queue |
| `schist context` | Dump session context |
| `schist schema` | Print or validate schema |
| `schist sync pull` / `sync push` | Pull updates from the hub / push local changes to it (spoke) |
| `schist hooks reinstall` | Refresh the pre-commit and post-commit hooks from the canonical templates |
| `schist hub participant add\|rename\|remove` | Manage hub participants |
| `schist hub grant` / `hub revoke` | Grant or revoke a participant's write on a directory |
| `schist hub key add\|list\|remove` | Pin SSH keys to participant identities |
| `schist hub security` | Toggle `security.require_pinned_identity` on the hub |

## Architecture

```
Agent ──MCP──▶ ┌─────────────────────────┐
               │     MCP Server (Node)    │
               │  tools → git-writer      │
               │          → sqlite-reader │
               └──────┬──────────┬────────┘
                      │ writes   │ reads
               ┌──────▼──┐  ┌────▼──────┐
               │ Git repo│  │ SQLite DB │
               │ (truth) │  │ (query)   │
               └──────┬──┘  └───────────┘
                      │ ingest (post-commit hook)
               ┌──────▼──────────┐
               │ Static Viewer   │
               │ D3.js + lunr.js │
               └─────────────────┘
```

- **Git is truth** — markdown + YAML, versioned, branched, mergeable
- **SQLite is query** — rebuilt from markdown on every commit, disposable
- **MCP is the interface** — agents read and write through standard protocol
- **Viewer is optional** — humans can browse, but agents don't need it

Full architecture: [docs/architecture.md](./docs/architecture.md). Schema: [schema/SCHEMA.md](./schema/SCHEMA.md). Data-model design (two-database contract, versioning, memory): [docs/data-model.md](./docs/data-model.md). Authoring conventions: [CONVENTIONS.md](./CONVENTIONS.md).

## Security

- Hub pre-receive hook enforces vault.yaml ACLs per-scope and per-agent
- No force-push and no history rewrite via MCP; `delete_note` removes a note in an ordinary commit, so git history keeps it
- Pre-commit hook rejects commits containing secrets/API keys
- Web viewer is static; the optional `schist serve` binds 127.0.0.1 and requires an access token on every request
  (other users of a shared host can reach 127.0.0.1) and a custom header on every POST. Its local agent reads the
  index read-only and can only file proposals, which a human approves before anything is written
- Write authorization enforced against `SCHIST_AGENT_ID` / `SCHIST_ALLOWED_AGENTS`
- `query_graph` rejects non-SELECT SQL

MCP read tools assume a trusted caller with full vault read access. Deployment
constraints and the full trust model are documented in [SECURITY.md](./SECURITY.md).

## Cross-Project Agent Memory

schist includes a shared memory subsystem scoped by agent identity. Any project using the schist MCP server can capture lessons, decisions, and blockers — and recall them from any other project on the same machine. Sharing is the default; scope entries with `project:<name>` tags, or set `SCHIST_MEMORY_DB` to give one project its own database. Memory does not sync between machines. Details: [`docs/cross-project-memory.md`](./docs/cross-project-memory.md).

## Getting Started

Full platform-specific setup guide: [`docs/getting-started.md`](./docs/getting-started.md)

**Requirements:** Node.js ≥ 22, Python ≥ 3.12 (its `sqlite3` module on SQLite ≥ 3.24 with FTS5; `schist serve` also needs the JSON functions), Git ≥ 2.30. Building the MCP server from source also needs npm ≥ 11.11 (Node 22 bundles npm 10; `npm install -g npm@latest`).

## License

schist is licensed under two licenses:

- **AGPL-3.0-or-later** for the MCP server (`mcp-server/`), the hub's pre-receive hook and the hub and server modules of the CLI (`hub_admin`, `hub_keys`, `hub_shell`, `pre_receive`, and `viewer/serve`, `viewer/agent`, `viewer/proposals`).
- **Apache-2.0** for everything else, including the rest of the CLI and library.

Every file names its license in an SPDX header or in [`REUSE.toml`](./REUSE.toml); see [`LICENSE`](./LICENSE) for the summary and [`LICENSES/`](./LICENSES) for the full texts. Copyright (c) 2026 Yibei Chen. Code published before this change, including release v0.2.0, remains available under the MIT License.

## Cite

If you use schist in your work, please cite it using [`CITATION.cff`](./CITATION.cff) (GitHub's "Cite this repository" button reads it).
