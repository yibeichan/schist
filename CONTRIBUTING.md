# Contributing to schist

Thanks for your interest. schist is an open-source, agent-first knowledge graph — we welcome contributions from humans and agents alike.

## Quick Start

```bash
# Clone
git clone https://github.com/yibeichan/schist.git
cd schist

# CLI (Python)
cd cli
uv pip install --system -e .
# or: pip install -e .

# MCP Server (Node.js)
cd ../mcp-server
npm install
npm run build
```

Verify everything works:

```bash
# CLI tests
python -m pytest cli/tests

# MCP server tests
cd mcp-server && npm test

# Integration check
schist doctor --vault /tmp/test-vault
```

## Development Setup

### Prerequisites

- Python ≥ 3.12
- Node.js ≥ 22
- npm ≥ 11.11 for work in `mcp-server/` (Node 22 bundles npm 10; run `npm install -g npm@latest`). `mcp-server/package.json` enforces this through `devEngines`, because npm before 11.11 rewrites `package-lock.json` without the `libc` fields that select glibc or musl builds of native dev dependencies. Put an npm that meets that floor first on `PATH` (installed globally, or with `npm install --prefix <dir> npm@latest` and `<dir>/node_modules/.bin` first on `PATH`). Running the newer npm through `npx` instead fails with `EBADDEVENGINES`.
- Git ≥ 2.30
- SQLite ≥ 3.24 with FTS5, in the library Python's `sqlite3` module loads (the MCP server brings its own); `schist serve` also needs the JSON functions

### Recommended

- [uv](https://docs.astral.sh/uv/) for Python dependency management
- Node via [nvm](https://github.com/nvm-sh/nvm) or [fnm](https://github.com/Schniz/fnm)

## How to Contribute

### Report Issues

Open a [GitHub Issue](https://github.com/yibeichan/schist/issues/new). Include:

- What you expected to happen
- What actually happened
- Steps to reproduce
- Your environment (`schist doctor` output if possible)

### Submit Changes

1. **Fork** the repo
2. **Create a branch** from `main`: `git checkout -b your-name/short-description`
3. **Make your changes** with clear, focused commits
4. **Run tests** before pushing:
   ```bash
   python -m pytest cli/tests
   cd mcp-server && npm test
   ```
   Run them with the Python environment you installed `cli/` into first on
   `PATH` (for example `export PATH="<venv>/bin:$PATH"`). The hub pre-receive
   hook the tests install starts with `#!/usr/bin/env python3` and imports
   `schist`, so the first `python3` on `PATH` must be Python 3.12 or newer with
   this checkout's `schist` installed; a system Python, or an older install,
   fails those tests.
5. **Push** your branch and open a Pull Request against `main`

### PR Conventions

- **One concern per PR** — don't mix features, fixes, and refactors
- **Write a clear description** — what changed, why, and how to verify
- **Update docs** if you changed behavior (README, docs/, CHANGELOG.md)
- **Add tests** for new functionality
- **Keep CHANGELOG.md** updated under `[Unreleased]`

### Commit Messages

Use conventional format:

```
type: short description

Longer explanation if needed.
```

Types: `feat`, `fix`, `docs`, `refactor`, `test`, `chore`, `perf`

If you're an AI agent, prefix with `[agent-name]:` — e.g. `[octopus]: update README`. This helps track who (or what) made the change.

## Project Structure

```
schist/
├── cli/              # Python CLI + ingestion
│   ├── schist/       # Source code
│   │   └── viewer/   # Static web viewer: builder + index.html (D3.js + lunr.js)
│   └── tests/        # CLI tests
├── mcp-server/       # Node.js MCP server
│   ├── src/          # TypeScript source
│   └── tests/        # Server tests
├── viewer/           # build.py: shim for `python viewer/build.py`
├── hooks/            # Git hooks (pre-commit, post-commit)
├── schema/           # Markdown schema specification
└── docs/             # Documentation (architecture.md is the overview)
```

## Architecture Overview

- **Git is truth** — all content is markdown + YAML in a git repo
- **SQLite is query** — rebuilt from markdown on every commit via post-commit hook
- **MCP Server** — the primary interface for agents (Node.js + TypeScript)
- **CLI** — fallback for agents + human command line (Python)
- **Viewer** — static HTML/JS, no server required

See [docs/architecture.md](./docs/architecture.md) for the full architecture.

## Code Style

- **TypeScript**: strict mode, no `any` without justification
- **Python**: follow existing patterns, type hints where practical
- **Markdown**: YAML frontmatter must conform to [schema/SCHEMA.md](./schema/SCHEMA.md)

## Security

- Never commit secrets, API keys, or tokens
- The pre-commit hook will reject commits containing common secret patterns
- If you find a security vulnerability, email the maintainer instead of opening a public issue

## License

Contributions are licensed under the license of the file they change (AGPL-3.0-or-later or Apache-2.0), as named in each file's SPDX header or in [`REUSE.toml`](./REUSE.toml) (see [`LICENSE`](./LICENSE)). A new code file takes an SPDX header with the license of the component it belongs to; `cli/tests/test_licensing.py` fails when a code file has none, or names a license other than its component's.

### Developer Certificate of Origin

Every commit must be signed off under the [Developer Certificate of Origin 1.1](https://developercertificate.org/), which certifies that you wrote the change or otherwise have the right to submit it under the project's licenses. Add the sign-off with `git commit -s`, which appends a line with your name and email:

```
Signed-off-by: Your Name <you@example.com>
```

The email must match the commit's author email. A DCO check on each pull request lists any commit without a matching sign-off; fix them with `git rebase --signoff main` and force-push the branch. The sign-off uses your current `git config user.email`, so it must be the email the commits were authored with.

## Questions?

Open an issue with the `question` label, or start a [Discussion](https://github.com/yibeichan/schist/discussions) if those are enabled.
