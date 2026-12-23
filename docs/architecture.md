# Architecture

How the parts of schist fit together. Each section links to the document that
specifies it in full.

## Overview

```
 agents                        people
   │ MCP                         │ shell
   ▼                             ▼
┌──────────────┐          ┌──────────────┐
│ MCP server   │          │ CLI          │
│ (TypeScript) │          │ (Python)     │
└──┬────────┬──┘          └──┬────────┬──┘
   │ commit │ query          │ commit │ query
   ▼        │                ▼        │
┌─────────────────────────────────┐   │
│ Vault: git repository of        │   │
│ Markdown notes (source of truth)│   │
└──┬───────────────────────────┬──┘   │
   │ post-commit hook: ingest  │      │
   ▼                           │ push / pull
┌─────────────────────────┐    ▼      │
│ Index: SQLite with FTS5 │  ┌──────────────────┐
│ .schist/schist.db       │◀─┤ Hub: bare git    │
└───────────┬─────────────┘  │ repo, pre-receive│
            │ schist build   │ hook checks ACLs │
            ▼                └──────────────────┘
   static viewer (D3, lunr)
```

- **The vault is the source of truth.** It is an ordinary git repository of
  Markdown files, separate from the schist source code.
- **The index is disposable.** Ingest rebuilds it from the Markdown files.
  Only the concept aliases, which are written directly to it, are carried over
  from one rebuild to the next.
- **The MCP server is the main interface for agents**; the CLI is for people,
  scripts and setup.
- **The hub is optional.** One machine with one vault needs no hub.

## Components

| Path | Language | Role |
|------|----------|------|
| `mcp-server/src/` | TypeScript | MCP tools: `tools.ts` handles each call, `git-writer.ts` commits notes, `sqlite-reader.ts` queries the index and agent memory |
| `cli/schist/ingest.py`, `schema.sql` | Python, SQL | Parse the vault and build the index |
| `cli/schist/commands.py`, `git_ops.py` | Python | CLI note commands, commits and the vault write lock |
| `cli/schist/sync.py` | Python | Vault setup, pull and push between a spoke and its hub |
| `cli/schist/pre_receive.py`, `rate_limit.py`, `hub_*.py` | Python | Hub: check pushes, pin SSH keys to identities, administer ACLs |
| `cli/schist/doctor.py` | Python | Check an installation |
| `cli/schist/viewer/` | Python, HTML | Build the static site; `serve.py` adds a loopback server with a proposal queue |
| `hooks/` | shell, Python | Git hooks installed into vaults and hubs |
| `schema/` | Markdown, JSON | Note format, `vault.yaml`, and contracts shared by both languages |

The two languages share files, not code: the vault, the index and the write
lock. Where both must apply the same rule, such as deriving a concept slug, a
JSON file in `schema/` states the cases and both test suites read it.

## Writing a note

1. The MCP server checks the caller's identity against
   `SCHIST_ALLOWED_AGENTS` or `SCHIST_AGENT_ID`, and the target path against
   the write grants in `vault.yaml` when that file is present.
2. It takes the vault write lock, `.schist/write.lock`. The CLI takes the same
   lock, so writers in different processes wait for each other.
3. It writes the file and commits only that write's paths, on the branch named
   by `write_branch` in `schist.yaml`. The pre-commit hook refuses content that
   looks like a secret.
4. The post-commit hook runs ingest, which rebuilds the index.
5. In a spoke, the server pushes to the hub in the background. If that push
   fails, `.schist/last-sync-error` records why, and later writes return
   `SYNC_DIRTY` until a sync succeeds.

CLI writes also commit and re-index, but do not push; `schist sync push` does.

## Reading

Searches and graph queries read the local index and never contact the hub.
`get_context` is the exception: in a spoke it first pulls, for at most 5
seconds, and then answers from whatever is local.

## Hub and spokes

Each machine has a clone of the vault, shallow by default, called a spoke. The hub
is a bare repository that every spoke pushes to over SSH. Its pre-receive hook
is where access is enforced: it works out who is pushing, compares every
changed file with that identity's grants in `vault.yaml`, and applies the rate
limits. Checks on the spoke only give an earlier error.

See [hub-spoke-setup.md](./hub-spoke-setup.md) for setup and
[sync-error-taxonomy.md](./sync-error-taxonomy.md) for how failures are
classified.

## Agent memory

Short-lived entries, such as decisions, lessons and blockers, go to a second
SQLite database in the user's home directory, outside any vault. It is shared
by the projects on one machine and does not sync. See
[cross-project-memory.md](./cross-project-memory.md).

## Viewer

`schist build` writes a static site that contains the full text of every note,
so publishing the site publishes the vault. `schist serve` serves it on
127.0.0.1 with an access token.

## Design decisions

- **Full-text search instead of embeddings.** FTS5 needs no model and no
  second service, and explicit connections carry the relations between notes.
- **Rebuild instead of incremental update.** A full rebuild cannot drift from
  the Markdown files.
- **Concept slugs are stable identifiers.** A concept's title can change; its
  slug does not.
- **Findings are extended, not rewritten.** A new result is a new note
  connected to the old one. Notes can be deleted, but the git history keeps
  them.
- **Python and TypeScript.** Ingest and the CLI use Python's Markdown and YAML
  libraries; the MCP server uses the TypeScript SDK.

## Further reading

- Note format: [schema/SCHEMA.md](../schema/SCHEMA.md)
- Access control file: [schema/vault-yaml.md](../schema/vault-yaml.md)
- Index and memory contracts: [data-model.md](./data-model.md)
- Security model: [SECURITY.md](../SECURITY.md)
- MCP tools and client setup: [mcp-setup.md](./mcp-setup.md)
