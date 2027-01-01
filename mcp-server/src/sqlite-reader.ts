// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import Database from "better-sqlite3";
import * as path from "path";
import * as os from "os";
import * as fs from "fs";
import { spawn, spawnSync } from "child_process";
import { createRequire } from "module";
import { fileURLToPath } from "url";
import { load as yamlLoad } from "js-yaml";
import type { SearchResult, Note, Concept, MemoryEntry, RecentMemoryEntry, AgentStateEntry, ConceptAlias } from "./types.js";
import { parseConnections as parseConnectionsSync } from "./markdown-parser.js";
import { validateOwner } from "./agent-identity.js";
import { noteIdShapeError } from "./note-id.js";

// ── Agent scope map (loaded from vault.yaml) ─────────────────────────────

interface ScopeCacheEntry {
  map: Map<string, string>;
  /** mtimeMs + size of vault.yaml when the map was built; -1/-1 when the file was missing/unreadable. */
  mtimeMs: number;
  size: number;
}

/** Map of vaultRoot → cached scope map keyed to the vault.yaml stat identity. */
const agentScopeCache: Map<string, ScopeCacheEntry> = new Map();

/**
 * Load participant default scopes from vault.yaml.
 * Supports both string[] and object[] participant formats.
 *
 * Cached per vaultRoot, invalidated when vault.yaml's mtime or size changes:
 * vault.yaml is operator-editable at runtime (scope renames, new agents), and
 * a process-lifetime cache made those edits silently invisible to
 * scope=inherit searches until an MCP server restart (#248). A statSync per
 * call is cheap relative to the SQLite query this map feeds. Size is checked
 * alongside mtime to narrow the same-mtime-tick edit window on coarse-
 * granularity filesystems.
 */
export function loadAgentScopeMap(vaultRoot: string): Map<string, string> {
  const vaultYamlPath = path.join(vaultRoot, "vault.yaml");
  let mtimeMs = -1;
  let size = -1;
  try {
    const st = fs.statSync(vaultYamlPath);
    mtimeMs = st.mtimeMs;
    size = st.size;
  } catch {
    // missing/unreadable — keep the sentinel identity so the empty map below
    // stays cached until the file appears
  }

  const cached = agentScopeCache.get(vaultRoot);
  if (cached && cached.mtimeMs === mtimeMs && cached.size === size) return cached.map;

  const agentScopeMap = new Map<string, string>();
  agentScopeCache.set(vaultRoot, { map: agentScopeMap, mtimeMs, size });
  try {
    if (mtimeMs < 0) return agentScopeMap;

    const raw = yamlLoad(fs.readFileSync(vaultYamlPath, "utf-8")) as Record<string, unknown>;
    const participants = raw.participants;
    if (!Array.isArray(participants)) return agentScopeMap;

    for (const p of participants) {
      if (typeof p === "string") {
        agentScopeMap.set(p, "global");
      } else if (p && typeof p === "object" && "name" in p) {
        const obj = p as { name: string; default_scope?: string };
        agentScopeMap.set(obj.name, obj.default_scope ?? "global");
      }
    }
  } catch {
    // vault.yaml malformed — use empty map (re-read on next change)
  }
  return agentScopeMap;
}

/** Reset cached scope map (for testing) */
export function resetAgentScopeMap(): void {
  agentScopeCache.clear();
}

/** Sanitize user input for FTS5 MATCH: quote each token to prevent query syntax injection. */
function sanitizeFtsQuery(raw: string): string {
  return raw
    .split(/\s+/)
    .filter(Boolean)
    .map(token => `"${token.replace(/"/g, '""')}"`)
    .join(" ");
}

// ── Index contract + schema staleness detection (#69, #339, #130 D3) ─────
//
// The vault index's cross-language contract — which tables schema.sql
// creates, which tables/columns readers require before trusting a DB, which
// tables survive rebuilds, and the schema version ingest stamps into
// `PRAGMA user_version` on completion — is single-sourced in
// <repo>/schema/index-contract.json and consumed both here and by
// cli/schist/index_contract.py. Duplicated per-language constants drift
// (#339: this file's required-tables mirror had dropped `docs`).
//
// Packaging: repo-root schema/ files ship with neither package (npm
// publishes dist/ only; the Python wheel carries cli/schist/ only), so each
// component bakes in a mirror and prefers the canonical file when the
// monorepo checkout is present — the default.yaml pattern (tools.ts). The
// mirror-vs-schema/ drift test in tests/index-contract.test.ts is what
// keeps the mirror honest.
//
// Staleness model: before every `openDb`, verify the DB has the required
// tables, the `docs` columns this reader SELECTs, and — when non-zero — the
// current index schema version. If anything is off, synchronously spawn
// `schist-ingest` to rebuild from markdown (rebuild IS the migration path;
// no ALTER migrations), then recheck. The check is cached per-vault
// per-process so it runs once per server start.

export interface IndexContract {
  schemaVersion: number;
  tables: readonly string[];
  requiredTables: readonly string[];
  requiredDocsColumns: readonly string[];
  rebuildSurvivors: readonly string[];
  /**
   * SHA-256 over the materialized schema (sqlite_master rows after running
   * schema.sql; recompute recipe in cli/schist/index_contract.py). Not
   * consumed at runtime — it exists so ANY DDL edit forces a visible
   * contract diff and a failing parity test in both suites, even when the
   * author forgets the schemaVersion bump or a requiredDocsColumns entry.
   */
  schemaSqlDigest: string;
}

// Columns the read paths SELECT from `docs` — a deliberate subset of the
// full DDL (readers don't need created_at/updated_at). Kept as a
// `new Set([...])` literal because cli/schist/doctor.py's MCP-schema-
// alignment check parses this exact declaration textually out of the
// compiled dist/sqlite-reader.js (_REQUIRED_DOCS_RE) — do not rename it or
// convert it to a derived expression.
const REQUIRED_DOCS_COLUMNS: ReadonlySet<string> = new Set([
  "id", "title", "date", "status", "tags", "concepts",
  "body", "scope", "source", "confidence", "file_ref",
]);

// Columns listConcepts() SELECTs from `concepts` (edgeCount and the alias
// columns are computed, not stored). Same `new Set([...])` literal rule as
// above: cli/schist/doctor.py parses it out of the compiled dist
// (_REQUIRED_CONCEPTS_RE). Exported so a test can hold it to the DDL.
export const REQUIRED_CONCEPTS_COLUMNS: ReadonlySet<string> = new Set([
  "slug", "title", "description", "tags",
]);
// The SELECT list is built from the constant, so the declaration doctor checks
// is the column list the query uses.
const CONCEPT_SELECT_COLUMNS = [...REQUIRED_CONCEPTS_COLUMNS].map((c) => `c.${c}`).join(", ");

// Baked-in mirror of <repo>/schema/index-contract.json. Do not edit one
// without the other — the drift test pins them equal as parsed JSON.
// concept_aliases sits in requiredTables so vaults upgraded from a
// pre-concept_aliases schema (which still have docs + paper_metadata)
// trigger an ingest rebuild before add_concept_alias hits "no such
// table" (#224). rebuildSurvivors is declarative — enforced by parity
// tests against schema.sql, not read at
// runtime; changing a SURVIVOR table's DDL needs an explicit copy-forward
// migration, because a version bump alone silently keeps the survivor's
// old shape (its CREATE is IF NOT EXISTS) while stamping the new version.
export const INDEX_CONTRACT_FALLBACK: IndexContract = {
  schemaVersion: 1,
  tables: ["docs", "concepts", "edges", "docs_fts", "paper_metadata", "concept_aliases"],
  requiredTables: ["docs", "paper_metadata", "concept_aliases"],
  requiredDocsColumns: [...REQUIRED_DOCS_COLUMNS],
  rebuildSurvivors: ["concept_aliases"],
  schemaSqlDigest: "6cd775da8d6592bdf38b4fa246f6d49400ee7d70b23934843c0232148f56e212",
};

function isNonEmptyStringArray(value: unknown): value is string[] {
  return Array.isArray(value) && value.length > 0 && value.every((v) => typeof v === "string");
}

// `PRAGMA user_version` is a signed 32-bit header field; a larger stamp
// would truncate on write, readers would never see their expected version,
// and every access would trigger a full rebuild — forever. Mirrors
// _MAX_SCHEMA_VERSION in cli/schist/index_contract.py.
const MAX_SCHEMA_VERSION = 0x7fffffff;

/**
 * Load the canonical contract from <repo>/schema/index-contract.json,
 * falling back to the baked-in mirror when the file is missing, unreadable,
 * or malformed (fail-open, like tools.ts's canonical-directories load — a
 * standalone install without the monorepo checkout must keep running).
 * A missing file is SILENT — the published npm package ships only dist/,
 * so absence is the normal production state there, not an anomaly worth
 * logging on every server start. Anything else (parse error, permissions,
 * failed validation) warns. `contractPathOverride` exists for tests.
 */
export function loadIndexContract(contractPathOverride?: string): IndexContract {
  // Resolves from both src/ (jest) and dist/ (production): either way the
  // repo root is two levels up from this file's directory.
  const hereDir = path.dirname(fileURLToPath(import.meta.url));
  const contractPath =
    contractPathOverride ?? path.resolve(hereDir, "..", "..", "schema", "index-contract.json");
  try {
    const raw = JSON.parse(fs.readFileSync(contractPath, "utf-8")) as Record<string, unknown>;
    if (
      typeof raw.schemaVersion === "number" &&
      Number.isInteger(raw.schemaVersion) &&
      raw.schemaVersion > 0 &&
      raw.schemaVersion <= MAX_SCHEMA_VERSION &&
      isNonEmptyStringArray(raw.tables) &&
      isNonEmptyStringArray(raw.requiredTables) &&
      isNonEmptyStringArray(raw.requiredDocsColumns) &&
      isNonEmptyStringArray(raw.rebuildSurvivors) &&
      typeof raw.schemaSqlDigest === "string" &&
      /^[0-9a-f]{64}$/.test(raw.schemaSqlDigest)
    ) {
      return raw as unknown as IndexContract;
    }
    console.warn(
      `schist: ${contractPath} is malformed; using the baked-in index-contract mirror.`,
    );
  } catch (e) {
    if ((e as NodeJS.ErrnoException).code !== "ENOENT") {
      const msg = e instanceof Error ? e.message : String(e);
      console.warn(
        `schist: ${contractPath} unreadable (${msg}); ` +
        `using the baked-in index-contract mirror.`,
      );
    }
  }
  return INDEX_CONTRACT_FALLBACK;
}

const INDEX_CONTRACT = loadIndexContract();

/**
 * The schema version a complete index carries in `PRAGMA user_version`
 * (0 = ingest in flight, or a pre-#244 DB). Stamped by ingest atomically
 * with the data commit; bumped only on DDL changes to schema.sql.
 */
export const INDEX_SCHEMA_VERSION: number = INDEX_CONTRACT.schemaVersion;

const requiredTables: ReadonlySet<string> = new Set(INDEX_CONTRACT.requiredTables);
const requiredDocsColumns: ReadonlySet<string> = new Set(INDEX_CONTRACT.requiredDocsColumns);

const verifiedVaults = new Set<string>();
const requireForWorker = createRequire(import.meta.url);
const betterSqlite3Path = requireForWorker.resolve("better-sqlite3");

const QUERY_GRAPH_DEFAULT_TIMEOUT_MS = 5_000;
const QUERY_GRAPH_DEFAULT_BYTE_BUDGET = 10 * 1024 * 1024;

function positiveIntEnv(name: string, fallback: number): number {
  const raw = process.env[name];
  if (raw === undefined || raw.trim() === "") return fallback;
  const parsed = Number.parseInt(raw, 10);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : fallback;
}

// Escape SQL LIKE wildcards so caller-supplied values match literally. The
// returned string is meant to be embedded in a LIKE pattern used with an
// `ESCAPE '\'` clause; backslash itself is escaped first. Without this, a `_`
// or `%` in a tag/scope/search term acts as a wildcard and produces
// false-positive matches (e.g. tag "machine_learning" matching
// "machine-learning"). See #225 / #229.
function escapeLike(value: string): string {
  return value.replace(/\\/g, "\\\\").replace(/%/g, "\\%").replace(/_/g, "\\_");
}

function maskSqlLiteralsAndComments(sql: string): string {
  const chars = [...sql];
  let i = 0;
  let state: "normal" | "single" | "double" | "backtick" | "bracket" | "line_comment" | "block_comment" = "normal";

  while (i < chars.length) {
    const ch = chars[i];
    const next = chars[i + 1] ?? "";

    if (state === "normal") {
      if (ch === "'") {
        state = "single";
      } else if (ch === "\"") {
        state = "double";
      } else if (ch === "`") {
        state = "backtick";
      } else if (ch === "[") {
        state = "bracket";
      } else if (ch === "-" && next === "-") {
        chars[i] = " ";
        chars[i + 1] = " ";
        i += 1;
        state = "line_comment";
      } else if (ch === "/" && next === "*") {
        chars[i] = " ";
        chars[i + 1] = " ";
        i += 1;
        state = "block_comment";
      }
    } else if (state === "single") {
      if (ch === "'" && next === "'") {
        chars[i] = " ";
        chars[i + 1] = " ";
        i += 1;
      } else if (ch === "'") {
        state = "normal";
      } else {
        chars[i] = " ";
      }
    } else if (state === "double") {
      if (ch === "\"" && next === "\"") {
        chars[i] = " ";
        chars[i + 1] = " ";
        i += 1;
      } else if (ch === "\"") {
        state = "normal";
      } else {
        chars[i] = " ";
      }
    } else if (state === "backtick") {
      // SQLite also accepts MySQL-style `...` identifier quoting; without this
      // state, a column legitimately named e.g. `delete` reaches the DML
      // keyword scan unmasked and gets falsely rejected as INVALID_SQL. See #253.
      if (ch === "`" && next === "`") {
        chars[i] = " ";
        chars[i + 1] = " ";
        i += 1;
      } else if (ch === "`") {
        state = "normal";
      } else {
        chars[i] = " ";
      }
    } else if (state === "bracket") {
      // Same for SQL-Server-style [...] identifier quoting (no escape form;
      // a `]` always closes the identifier).
      if (ch === "]") {
        state = "normal";
      } else {
        chars[i] = " ";
      }
    } else if (state === "line_comment") {
      if (ch === "\n") {
        state = "normal";
      } else {
        chars[i] = " ";
      }
    } else if (state === "block_comment") {
      if (ch === "*" && next === "/") {
        chars[i] = " ";
        chars[i + 1] = " ";
        i += 1;
        state = "normal";
      } else {
        chars[i] = " ";
      }
    }

    i += 1;
  }

  return chars.join("");
}

/** Test-only — clears the per-process verified-vaults cache so drift detection re-fires. */
export function resetSchemaCacheForTesting(): void {
  verifiedVaults.clear();
}

function ensureSchemaCurrent(vaultRoot: string): void {
  if (verifiedVaults.has(vaultRoot)) return;

  // Skip drift detection on inline-DB test fixtures (no schist.yaml present).
  // Production vaults always carry a schist.yaml config — its presence is
  // what distinguishes "real vault that should auto-heal" from "test
  // fixture with a hand-crafted DB that should be left alone".
  if (!fs.existsSync(path.join(vaultRoot, "schist.yaml"))) {
    verifiedVaults.add(vaultRoot);
    return;
  }

  const dbPath = path.join(vaultRoot, ".schist", "schist.db");
  // Three staleness signals, all repaired by the same rebuild (missing DB
  // file stays out of scope — the Python `get_db` owns first-build):
  //   - a required table is missing (#224; `docs` included since #339 — a
  //     DB without docs is unusable for every read path, and this reader
  //     must not depend on a Python read having healed it first);
  //   - the `docs` table exists but lacks a column this reader SELECTs
  //     (pre-#69 upgrade hazard — also the only net for pre-marker DBs,
  //     which are exempt from the version check below);
  //   - `user_version` is non-zero but not INDEX_SCHEMA_VERSION (#130 D3):
  //     the DB was completed by a different schema.sql generation. 0 is
  //     exempt — it means an ingest is in flight or the DB predates the
  //     #244 marker — UNLESS docs is also empty (#350): a SIGKILL during
  //     ingest commits the schema (executescript auto-commits) but rolls
  //     back the data transaction AND the version stamp, leaving valid
  //     empty tables at user_version=0 that every other check accepts.
  //     Mirrors Python get_db's disambiguation (cli/schist/sqlite_query.py,
  //     #244): version 0 + empty docs = ingest never completed → rebuild;
  //     version 0 + rows = genuine pre-marker DB → leave it alone.
  const checkMissing = (): string[] => {
    try {
      const db = new Database(dbPath, { readonly: true });
      db.pragma("busy_timeout = 5000");
      try {
        const tableRows = db.prepare(
          "SELECT name FROM sqlite_master WHERE type = 'table'",
        ).all() as Array<{ name: string }>;
        const tables = new Set(tableRows.map((r) => r.name));
        const missing = [...requiredTables]
          .filter((t) => !tables.has(t))
          .map((t) => `table:${t}`);
        const cols = db.pragma("table_info(docs)") as Array<{ name: string }>;
        if (cols.length > 0) {
          const present = new Set(cols.map((c) => c.name));
          missing.push(
            ...[...requiredDocsColumns]
              .filter((c) => !present.has(c))
              .map((c) => `column:docs.${c}`),
          );
        }
        const version = db.pragma("user_version", { simple: true }) as number;
        if (version !== 0 && version !== INDEX_SCHEMA_VERSION) {
          missing.push(`user_version:${version} (expected ${INDEX_SCHEMA_VERSION})`);
        } else if (version === 0 && tables.has("docs")) {
          // #350 SIGKILL-artifact disambiguation. Gated on the docs table
          // existing: if it's missing, the requiredTables check above has
          // already flagged the DB, and probing it here would throw into the
          // out-of-scope catch below, masking that finding.
          const hasRows = db
            .prepare("SELECT EXISTS(SELECT 1 FROM docs) AS present")
            .get() as { present: number };
          if (!hasRows.present) {
            missing.push("user_version:0 with empty docs (ingest never completed)");
          }
        }
        return missing;
      } finally {
        db.close();
      }
    } catch {
      return []; // DB file missing or corrupt — out of scope
    }
  };

  if (checkMissing().length === 0) {
    verifiedVaults.add(vaultRoot);
    return;
  }

  if (runIngestSync(vaultRoot).transientLock) {
    // Transient write contention, not schema drift (#354 parity). While the
    // first index is being built, or while an ingest that predates the
    // one-transaction rebuild runs, the committed snapshot can look unfinished
    // (no tables, or version 0 with empty docs) until the writer commits. Our
    // rebuild then races the live writer and the
    // spawned schist-ingest fails with SQLITE_BUSY. That is self-healing —
    // the in-flight ingest will finish and restamp — so serve the existing
    // DB now (results may be incomplete) rather than misframing it as fatal
    // drift. The vault is deliberately NOT marked verified, so the next tool
    // call re-probes once the writer releases the lock.
    return;
  }

  // Verify ingest actually fixed the staleness. Catches the deployment-skew
  // case — a newer mcp-server paired with an older installed schist-ingest:
  // the rebuild succeeds but reproduces the same out-of-date schema (and
  // stamps the OLD version). Without this recheck-then-typed-error, the
  // server would either throw `no such column` with no hint at the real
  // problem or re-run a full vault rebuild on every tool call.
  const stillMissing = checkMissing();
  if (stillMissing.length > 0) {
    throw new Error(
      `Vault index is still stale after a schist-ingest rebuild (${stillMissing.join(", ")}). ` +
      `This MCP server and the installed schist-ingest disagree about the index schema — ` +
      `most often schist-ingest is older than this MCP server. ` +
      `Upgrade it: \`uv tool install --reinstall --force <path-to-schist/cli>\`. ` +
      `If the error persists, the skew is reversed (stale MCP dist): rebuild with ` +
      `\`cd <schist>/mcp-server && npm run build\` and restart — \`schist doctor\`'s ` +
      `"Index schema version" and "MCP schema alignment" checks diagnose the direction.`,
    );
  }
  verifiedVaults.add(vaultRoot);
}

/**
 * Rebuild the vault index by spawning schist-ingest. Returns
 * `{ transientLock: true }` when the rebuild was skipped because the DB was
 * locked by a concurrent writer (SQLITE_BUSY) — a self-healing condition the
 * caller serves through rather than treats as schema drift (#354 parity).
 * Every other failure (timeout, genuine ingest error) still throws.
 */
function runIngestSync(vaultRoot: string): { transientLock: boolean } {
  // Mirrors SCHIST_INGEST_BIN handling in tools.ts:schistCliBin. Duplicated
  // here (1 line) rather than imported to avoid a tools→reader→tools cycle.
  const ingestBin = process.env.SCHIST_INGEST_BIN?.trim() || "schist-ingest";
  const dbPath = path.join(vaultRoot, ".schist", "schist.db");
  // A full vault rebuild can be slow on large vaults / slow disks, so the
  // ceiling is generous — but it MUST exist. Without it, a stalled
  // schist-ingest (I/O contention, filesystem lock) blocks the MCP server
  // forever on the first read after schema drift, since openDb → every read
  // tool routes through here (#247). Env-overridable.
  const timeoutMs = Number(process.env.SCHIST_INGEST_TIMEOUT_MS) || 120000;
  const res = spawnSync(ingestBin, ["--vault", vaultRoot, "--db", dbPath], {
    cwd: vaultRoot,
    stdio: ["ignore", "ignore", "pipe"],
    encoding: "utf-8",
    timeout: timeoutMs,
  });
  // spawnSync sets res.error to an ETIMEDOUT Error and kills the child on
  // timeout; surface that as an actionable message rather than a raw spawn err.
  if (res.error && (res.error as NodeJS.ErrnoException).code === "ETIMEDOUT") {
    throw new Error(
      `schist-ingest timed out after ${timeoutMs}ms during schema-drift rebuild — ` +
      `the vault may be very large or the process stalled. ` +
      `Raise SCHIST_INGEST_TIMEOUT_MS if the vault legitimately needs longer.`,
    );
  }
  if (res.error || res.status !== 0) {
    const stderr = (res.stderr ?? "").toString().trim();
    // SQLITE_BUSY / "database is locked" means a concurrent writer (a live
    // Python ingest on a same-host WAL spoke) holds the DB. That ingest
    // owns the rebuild and will restamp on completion, so this is transient,
    // not schema drift — mirror #354's Python get_db (warn + serve existing)
    // instead of throwing the skew error. Only the lock case is softened.
    const combined = `${stderr}\n${res.error?.message ?? ""}`;
    if (/database is locked|SQLITE_BUSY/i.test(combined)) {
      console.warn(
        "schist: vault index busy — another writer is rebuilding it; " +
        "results may be incomplete, retry shortly.",
      );
      return { transientLock: true };
    }
    throw new Error(
      `schist-ingest failed during schema-drift rebuild: ${
        res.error?.message ?? stderr ?? `exit ${res.status}`
      }`,
    );
  }
  return { transientLock: false };
}

function openDb(vaultRoot: string, opts?: { readonly?: boolean }): Database.Database {
  ensureSchemaCurrent(vaultRoot);
  const dbPath = path.join(vaultRoot, ".schist", "schist.db");
  const readonly = opts?.readonly ?? true;
  const db = new Database(dbPath, { readonly });
  // Grace period for residual lock contention (e.g. WAL checkpoints during
  // ingest); without it the first concurrent read fails hard with
  // SQLITE_BUSY. Matches openMemoryDb. See #254.
  db.pragma("busy_timeout = 5000");
  if (!readonly) {
    db.pragma("foreign_keys = ON");
  }
  return db;
}

export function searchNotes(
  vaultRoot: string,
  query: string,
  opts?: { limit?: number; status?: string; tags?: string[]; scope?: string; owner?: string; offset?: number; confidence?: "low" | "medium" | "high" }
): SearchResult[] {
  const db = openDb(vaultRoot);
  try {
    const limit = opts?.limit ?? 20;
    const offset = opts?.offset ?? 0;
    let sql = `
      SELECT docs.id, docs.title, docs.date, docs.status, docs.tags, docs.scope, docs.confidence,
             snippet(docs_fts, 1, '<b>', '</b>', '...', 20) as snippet
      FROM docs_fts
      JOIN docs ON docs.rowid = docs_fts.rowid
      WHERE docs_fts MATCH ?
    `;
    const params: unknown[] = [sanitizeFtsQuery(query)];

    if (opts?.status) {
      sql += ` AND docs.status = ?`;
      params.push(opts.status);
    }

    if (opts?.tags && opts.tags.length > 0) {
      for (const tag of opts.tags) {
        sql += ` AND docs.tags LIKE ? ESCAPE '\\'`;
        params.push(`%"${escapeLike(tag)}"%`);
      }
    }

    if (opts?.confidence) {
      sql += ` AND docs.confidence = ?`;
      params.push(opts.confidence);
    }

    // ORDER BY is assembled in three layers so OFFSET pagination is stable:
    //   1. scope=inherit prepends a `CASE WHEN scope=callingScope THEN 0 ELSE 1`
    //      so the agent's own scope outranks 'global'.
    //   2. bm25(docs_fts) provides FTS relevance ordering.
    //   3. docs.id ASC is the deterministic tiebreaker (required for stable
    //      LIMIT/OFFSET).
    const orderClauses: string[] = [];

    if (opts?.scope) {
      if (opts.scope === "inherit") {
        // Resolve calling scope: per-call owner > SCHIST_AGENT_NAME > SCHIST_AGENT_ID > "".
        // Per-call owner is the only signal under SCHIST_ALLOWED_AGENTS-only
        // deployments (shared MCP server, no per-process env identity); without
        // it, scope-inherit silently collapses to "global" for every agent.
        const scopeMap = loadAgentScopeMap(vaultRoot);
        const agentName =
          opts.owner ?? process.env.SCHIST_AGENT_NAME ?? process.env.SCHIST_AGENT_ID;
        const callingScope = scopeMap.get(agentName ?? "") ?? "global";
        // The LIKE branch matches sub-scopes (`callingScope/...`); escape the
        // value so a `_`/`%` in the scope name can't act as a wildcard and pull
        // in a sibling scope (e.g. "my_project" matching "my-project"). The two
        // `= ?` comparisons are exact equality and need no escaping. See #229.
        sql += ` AND (docs.scope = 'global' OR docs.scope = ? OR docs.scope LIKE ? || '/%' ESCAPE '\\')`;
        params.push(callingScope, escapeLike(callingScope));
        orderClauses.push(`CASE WHEN docs.scope = ? THEN 0 ELSE 1 END`);
        params.push(callingScope);
      } else {
        sql += ` AND docs.scope = ?`;
        params.push(opts.scope);
      }
    }

    orderClauses.push("bm25(docs_fts)");
    orderClauses.push("docs.id ASC");
    sql += ` ORDER BY ${orderClauses.join(", ")}`;

    sql += ` LIMIT ? OFFSET ?`;
    params.push(limit, offset);

    const rows = db.prepare(sql).all(...params) as Record<string, unknown>[];
    return rows.map((row) => {
      const conf = row.confidence;
      return {
        id: row.id as string,
        title: row.title as string,
        date: (row.date as string) ?? "",
        status: (row.status as string | null) ?? null,
        tags: row.tags ? JSON.parse(row.tags as string) : [],
        snippet: (row.snippet as string) ?? "",
        scope: (row.scope as string) ?? undefined,
        confidence: (conf === "low" || conf === "medium" || conf === "high") ? conf : undefined,
      };
    });
  } finally {
    db.close();
  }
}

export function getNote(vaultRoot: string, id: string): Note | null {
  const db = openDb(vaultRoot);
  try {
    const row = db.prepare("SELECT * FROM docs WHERE id = ?").get(id) as Record<string, unknown> | undefined;
    if (!row) return null;

    const body = (row.body as string) ?? "";
    // docs.body is the text ingest read the edges from (connection_body), so
    // reading it again gives the indexed edges; show only connections the
    // edges table holds as well, so a stale or older index never shows an
    // edge it does not have.
    const indexed = new Set(
      (db.prepare("SELECT target, type FROM edges WHERE source = ?").all(id) as { target: string; type: string }[])
        .map((e) => `${e.type}\u0000${e.target}`),
    );
    const connections = parseConnectionsSync(body).filter((c) => indexed.has(`${c.type}\u0000${c.target}`));

    const conf = row.confidence;
    const note: Note = {
      id: row.id as string,
      title: row.title as string,
      date: (row.date as string) ?? "",
      status: (row.status as string | null) ?? null,
      tags: row.tags ? JSON.parse(row.tags as string) : [],
      concepts: row.concepts ? JSON.parse(row.concepts as string) : [],
      body,
      connections,
      scope: (row.scope as string) ?? undefined,
      source: (row.source === "human" || row.source === "agent") ? row.source as "human" | "agent" : undefined,
      confidence: (conf === "low" || conf === "medium" || conf === "high") ? conf : undefined,
      file_ref: typeof row.file_ref === "string" && row.file_ref ? row.file_ref : undefined,
    };

    // Concept notes carry their alias links so a reader landing on a
    // duplicate is redirected to the canonical (#489).
    const alias = conceptNoteAliasInfo(db, note.id);
    if (alias.alias_of) note.alias_of = alias.alias_of;
    if (alias.aliases) note.aliases = alias.aliases;

    return note;
  } finally {
    db.close();
  }
}

/**
 * Return notes that link TO any of `targets` (inbound edges), excluding the
 * note itself (`selfId`). Used by delete_note (#119) to refuse-or-cascade when
 * removing a note would leave dangling `## Connections` references elsewhere.
 *
 * `targets` is usually a single vault-relative path, but for a concept note it
 * also includes the bare slug, because edges to concepts are stored either as
 * `concepts/<slug>.md` or `<slug>` (see conceptEdgeJoinCondition below). A
 * single-token query would miss the bare-slug form.
 *
 * Reads the SQLite graph index, which is rebuilt from markdown on every commit
 * (ingest.py drops + repopulates `edges`). It can lag a just-written note until
 * the post-commit ingest finishes; delete_note re-reads each source file from
 * disk before stripping, so a stale row never causes a bad edit — at worst a
 * missed one.
 */
export function inboundEdges(
  vaultRoot: string,
  targets: string[],
  selfId: string
): Array<{ source: string; type: string }> {
  if (targets.length === 0) return [];
  const db = openDb(vaultRoot);
  try {
    const placeholders = targets.map(() => "?").join(", ");
    return db
      .prepare(
        `SELECT DISTINCT source, type FROM edges WHERE target IN (${placeholders}) AND source != ? ORDER BY source`
      )
      .all(...targets, selfId) as Array<{ source: string; type: string }>;
  } finally {
    db.close();
  }
}

function conceptEdgeJoinCondition(edgeAlias: string, conceptAlias: string): string {
  return `(
    ${edgeAlias}.source = ${conceptAlias}.slug OR
    ${edgeAlias}.target = ${conceptAlias}.slug OR
    ${edgeAlias}.source = 'concepts/' || ${conceptAlias}.slug || '.md' OR
    ${edgeAlias}.target = 'concepts/' || ${conceptAlias}.slug || '.md'
  )`;
}

/**
 * Alias links for a note id when it is a concept note, else {}. Casefolded
 * axis match (concepts/ vs Concepts/, #473 ladder); slugs in the index are
 * already normalized lowercase. Shared by getNote and the file-based
 * get_note tool handler (which never opens the index otherwise).
 */
function conceptNoteAliasInfo(
  db: Database.Database,
  id: string
): { alias_of?: string; aliases?: string[] } {
  const parts = id.split("/");
  if (
    parts.length !== 2 ||
    parts[0].toLowerCase() !== "concepts" ||
    !parts[1].toLowerCase().endsWith(".md") ||
    !hasConceptAliases(db)
  ) {
    return {};
  }
  const slug = parts[1].slice(0, -3).toLowerCase();
  const out: { alias_of?: string; aliases?: string[] } = {};
  const aliasOf = db
    .prepare(
      `SELECT canonical_slug FROM concept_aliases WHERE duplicate_slug = ?
       ORDER BY created_at DESC, canonical_slug ASC LIMIT 1`
    )
    .get(slug) as { canonical_slug: string } | undefined;
  if (aliasOf) out.alias_of = aliasOf.canonical_slug;
  const aliases = (db
    .prepare(
      "SELECT duplicate_slug FROM concept_aliases WHERE canonical_slug = ? ORDER BY duplicate_slug ASC"
    )
    .all(slug) as { duplicate_slug: string }[])
    .map((r) => r.duplicate_slug);
  if (aliases.length > 0) out.aliases = aliases;
  return out;
}

/**
 * Best-effort alias links for a concept note id. For the file-based get_note
 * tool: the note FILE is the source of truth there, so a missing/locked/
 * stale index degrades to "no alias info" rather than failing the read.
 *
 * Deliberately NOT openDb: that runs ensureSchemaCurrent, whose auto-heal
 * spawnSyncs a full schist-ingest (up to 120s, blocking the event loop) — on
 * a persistently skewed index EVERY get_note would pay that before degrading,
 * in precisely the broken-index scenario this tool must survive. A raw
 * readonly open reads whatever index exists, stale included. The id-shape
 * check runs before any I/O so non-concept reads never touch the DB at all.
 */
/**
 * The (type, target) pairs the index holds for edges from `source`, keyed
 * `${type}\u0000${target}`, or null when the index cannot be read (missing,
 * locked, older schema). update_note grandfathers out-of-vocabulary
 * connection lines only when ingest indexed them, which this answers from
 * the index itself rather than from a re-read of the file.
 */
export function tryIndexedEdgeKeys(vaultRoot: string, source: string): Set<string> | null {
  try {
    const db = new Database(path.join(vaultRoot, ".schist", "schist.db"), {
      readonly: true,
      fileMustExist: true,
    });
    try {
      db.pragma("busy_timeout = 5000");
      const rows = db.prepare("SELECT type, target FROM edges WHERE source = ?").all(source) as
        { type: string; target: string }[];
      return new Set(rows.map((r) => `${r.type}\u0000${r.target}`));
    } finally {
      db.close();
    }
  } catch {
    return null;
  }
}

/**
 * Whether the index on disk has every note in `present` and none in `absent`.
 * A raw read-only open, so asking never triggers a rebuild; false when the
 * index cannot answer.
 */
export function indexHolds(vaultRoot: string, present: string[], absent: string[]): boolean {
  try {
    const db = new Database(path.join(vaultRoot, ".schist", "schist.db"), {
      readonly: true,
      fileMustExist: true,
    });
    try {
      db.pragma("busy_timeout = 5000");
      const row = db.prepare("SELECT 1 FROM docs WHERE id = ?");
      return present.every((id) => row.get(id) !== undefined) && absent.every((id) => row.get(id) === undefined);
    } finally {
      db.close();
    }
  } catch {
    return false;
  }
}

/**
 * The subset of `slugs` that has a row in the index's concepts table (aliased
 * duplicates have rows of their own), or null when the index cannot answer.
 * Like tryIndexedEdgeKeys this is a raw read-only open, so a write that checks
 * slugs never triggers a rebuild and stays possible before the first ingest.
 *
 * Null covers two situations that are told apart. No database file, or a
 * database without a concepts table, is the state before the first ingest and
 * returns null silently. Any other failure (a database locked past the busy
 * timeout, the table mid-rebuild during an ingest, an unreadable file, the
 * native module failing to load) also returns null, so the caller allows the
 * write, but is reported on stderr with the error message, once per call (so
 * once per write, not once per slug).
 */
export function tryKnownConceptSlugs(vaultRoot: string, slugs: string[]): Set<string> | null {
  const dbPath = path.join(vaultRoot, ".schist", "schist.db");
  const reportUnreadable = (e: unknown): null => {
    const message = e instanceof Error ? e.message : String(e);
    console.error(`[schist] concept existence check skipped, the index could not be read: ${message}`);
    return null;
  };
  // Only a missing path is the quiet "no index yet" case. lstat does not follow
  // a symlink, so a dangling link or an unreadable .schist directory (EACCES,
  // ENOTDIR) goes on to the reported branch instead of looking like no index.
  // The report names the error code and the vault-relative path, not the
  // message, which would carry the vault's absolute path into the log.
  try {
    fs.lstatSync(dbPath);
  } catch (e) {
    const code = (e as NodeJS.ErrnoException).code;
    return code === "ENOENT" ? null : reportUnreadable(`${code ?? "error"} on .schist/schist.db`);
  }
  try {
    const db = new Database(dbPath, { readonly: true, fileMustExist: true });
    try {
      db.pragma("busy_timeout = 5000");
      const stmt = db.prepare("SELECT 1 FROM concepts WHERE slug = ?");
      return new Set(slugs.filter((slug) => stmt.get(slug) !== undefined));
    } finally {
      db.close();
    }
  } catch (e) {
    const message = e instanceof Error ? e.message : String(e);
    return /no such table: concepts/.test(message) ? null : reportUnreadable(e);
  }
}

/** Primary-key lookups in the index. */
export interface IndexLookup {
  hasDoc(id: string): boolean;
  /** Null when there is no such concept. `described` is false for a slug that
   * only a note's `concepts:` named. */
  concept(slug: string): { described: boolean } | null;
  /** Run \`read\` in one read transaction, so it locks the database once. */
  snapshot(read: () => void): void;
}

/**
 * Run `use` on the index as it is on disk, or return null without calling it
 * when there is none. Like tryKnownConceptSlugs this never triggers a rebuild,
 * and it waits only briefly on a locked database, since a rebuild takes longer
 * on a larger vault. A failure throws.
 */
export async function withIndexLookup<T>(
  vaultRoot: string,
  use: (index: IndexLookup) => Promise<T>,
): Promise<T | null> {
  const dbPath = path.join(vaultRoot, ".schist", "schist.db");
  if (!fs.existsSync(dbPath)) return null;
  const db = new Database(dbPath, { readonly: true, fileMustExist: true });
  try {
    db.pragma("busy_timeout = 100");
    const doc = db.prepare("SELECT 1 FROM docs WHERE id = ?");
    const concept = db.prepare("SELECT description IS NOT NULL AS described FROM concepts WHERE slug = ?");
    return await use({
      snapshot: (read) => db.transaction(read)(),
      hasDoc: (id) => doc.get(id) !== undefined,
      concept: (slug) => {
        const row = concept.get(slug) as { described: number } | undefined;
        return row ? { described: row.described === 1 } : null;
      },
    });
  } finally {
    db.close();
  }
}

export function tryConceptNoteAliasInfo(
  vaultRoot: string,
  id: string
): { alias_of?: string; aliases?: string[] } {
  const parts = id.split("/");
  if (
    parts.length !== 2 ||
    parts[0].toLowerCase() !== "concepts" ||
    !parts[1].toLowerCase().endsWith(".md")
  ) {
    return {};
  }
  try {
    const db = new Database(path.join(vaultRoot, ".schist", "schist.db"), {
      readonly: true,
      fileMustExist: true,
    });
    try {
      db.pragma("busy_timeout = 5000");
      return conceptNoteAliasInfo(db, id);
    } finally {
      db.close();
    }
  } catch {
    return {};
  }
}

/**
 * True when this DB has the concept_aliases side table. Production DBs always
 * do (it sits in requiredTables), but test fixtures and pre-alias-era indexes
 * may not — alias annotation degrades to "no aliases" instead of erroring.
 */
function hasConceptAliases(db: Database.Database): boolean {
  return !!db
    .prepare("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'concept_aliases'")
    .get();
}

// Correlated subqueries annotating a concepts row `c` with its alias links:
// aliasOf = the canonical this slug is a duplicate of (NULL when it isn't
// one); aliases = JSON array of duplicates pointing at this slug. Written by
// add_concept_alias, which maintains a flat depth-1 forest, so a single hop
// fully resolves (#489). ORDER BY makes the legacy multi-canonical case
// deterministic; post-#489 writes keep one canonical per duplicate.
const ALIAS_OF_SUBQUERY =
  `(SELECT a.canonical_slug FROM concept_aliases a
     WHERE a.duplicate_slug = c.slug
     ORDER BY a.created_at DESC, a.canonical_slug ASC LIMIT 1)`;
const ALIASES_SUBQUERY =
  `(SELECT json_group_array(a.duplicate_slug)
      FROM (SELECT duplicate_slug FROM concept_aliases
             WHERE canonical_slug = c.slug ORDER BY duplicate_slug ASC) a)`;

export function listConcepts(
  vaultRoot: string,
  opts?: { tags?: string[]; search?: string; limit?: number; offset?: number }
): Concept[] {
  const db = openDb(vaultRoot);
  try {
    const limit = opts?.limit ?? 50;
    const offset = opts?.offset ?? 0;
    const withAliases = hasConceptAliases(db);
    const aliasCols = withAliases
      ? `, ${ALIAS_OF_SUBQUERY} as aliasOf, ${ALIASES_SUBQUERY} as aliases`
      : "";
    let sql = `
      SELECT ${CONCEPT_SELECT_COLUMNS},
             COUNT(e.id) as edgeCount${aliasCols}
      FROM concepts c
      LEFT JOIN edges e ON ${conceptEdgeJoinCondition("e", "c")}
    `;
    const params: unknown[] = [];
    const where: string[] = [];

    if (opts?.search) {
      where.push(`(c.title LIKE ? ESCAPE '\\' OR c.description LIKE ? ESCAPE '\\')`);
      const escaped = `%${escapeLike(opts.search)}%`;
      params.push(escaped, escaped);
    }

    if (opts?.tags && opts.tags.length > 0) {
      for (const tag of opts.tags) {
        where.push(`c.tags LIKE ? ESCAPE '\\'`);
        params.push(`%"${escapeLike(tag)}"%`);
      }
    }

    if (where.length > 0) sql += ` WHERE ${where.join(" AND ")}`;
    // c.slug ASC tiebreaker is required for stable LIMIT/OFFSET pagination.
    sql += ` GROUP BY c.slug ORDER BY edgeCount DESC, c.slug ASC LIMIT ? OFFSET ?`;
    params.push(limit, offset);

    const rows = db.prepare(sql).all(...params) as Record<string, unknown>[];
    return rows.map((row) => {
      const concept: Concept = {
        slug: row.slug as string,
        title: row.title as string,
        description: (row.description as string) ?? "",
        tags: row.tags ? JSON.parse(row.tags as string) : [],
        edgeCount: (row.edgeCount as number) ?? 0,
      };
      if (typeof row.aliasOf === "string") concept.aliasOf = row.aliasOf;
      if (typeof row.aliases === "string") {
        const aliases = JSON.parse(row.aliases) as string[];
        if (aliases.length > 0) concept.aliases = aliases;
      }
      return concept;
    });
  } finally {
    db.close();
  }
}

type QueryGraphResult = { columns: string[]; rows: unknown[][]; rowCount: number };

function runQueryGraphChild(
  dbPath: string,
  sql: string,
  params: unknown[],
  opts: { timeoutMs: number; byteBudget: number }
): Promise<QueryGraphResult> {
  const childSource = `
    const Database = require(${JSON.stringify(betterSqlite3Path)});

    function jsonBytes(value) {
      return Buffer.byteLength(JSON.stringify(value), "utf8");
    }

    function respond(payload) {
      process.stdout.write(JSON.stringify(payload));
    }

    let input = "";
    process.stdin.setEncoding("utf8");
    process.stdin.on("data", (chunk) => { input += chunk; });
    process.stdin.on("end", () => {
      try {
        const request = JSON.parse(input);
        const db = new Database(request.dbPath, { readonly: true });
        db.pragma("busy_timeout = " + request.busyTimeoutMs);
        try {
          const stmt = db.prepare(request.sql);
          const columns = stmt.columns().map((c) => c.name);
          const rows = [];
          let totalBytes = jsonBytes({ columns, rows: [], rowCount: 0 });

          for (const row of stmt.iterate(...request.params)) {
            const rowValues = columns.map((c) => row[c]);
            totalBytes += jsonBytes(rowValues) + 1;
            if (totalBytes > request.byteBudget) {
              const err = new Error(
                "query_graph response exceeds byte budget (" +
                totalBytes + " > " + request.byteBudget + " bytes)"
              );
              err.error = "QUERY_RESPONSE_TOO_LARGE";
              throw err;
            }
            rows.push(rowValues);
          }

          respond({
            ok: true,
            result: { columns, rows, rowCount: rows.length },
          });
        } finally {
          db.close();
        }
      } catch (e) {
        respond({
          ok: false,
          error: {
            error: e && (e.error || e.code) || "INVALID_SQL",
            message: e && e.message || String(e),
            stack: e && e.stack,
          },
        });
      }
    });
  `;

  return new Promise<QueryGraphResult>((resolve, reject) => {
    const child = spawn(process.execPath, ["-e", childSource], {
      stdio: ["pipe", "pipe", "pipe"],
    });
    let settled = false;
    let stdout = "";
    let stderr = "";
    const finish = (fn: () => void): void => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      fn();
    };
    const timer = setTimeout(() => {
      child.kill("SIGTERM");
      setTimeout(() => child.kill("SIGKILL"), 500).unref?.();
      finish(() => {
        reject(Object.assign(
          new Error(`query_graph exceeded timeout (${opts.timeoutMs}ms)`),
          { error: "QUERY_TIMEOUT" },
        ));
      });
    }, opts.timeoutMs);
    timer.unref?.();

    child.stdout.on("data", (chunk: Buffer) => { stdout += chunk.toString("utf8"); });
    child.stderr.on("data", (chunk: Buffer) => { stderr += chunk.toString("utf8"); });
    child.on("error", (err) => finish(() => reject(err)));
    child.on("close", (code, signal) => {
      finish(() => {
        if (code !== 0) {
          reject(Object.assign(
            new Error(`query_graph child exited with code ${code ?? "null"}${signal ? ` signal ${signal}` : ""}: ${stderr.trim()}`),
            { error: "QUERY_GRAPH_EXECUTOR_ERROR" },
          ));
          return;
        }
        let message: {
          ok: boolean;
          result?: QueryGraphResult;
          error?: { error?: string; message?: string; stack?: string };
        };
        try {
          message = JSON.parse(stdout);
        } catch {
          reject(Object.assign(
            new Error(`query_graph child returned invalid JSON: ${stdout.slice(0, 200)}`),
            { error: "QUERY_GRAPH_EXECUTOR_ERROR" },
          ));
          return;
        }
        if (message.ok && message.result) {
          resolve(message.result);
          return;
        }
        const err = Object.assign(
          new Error(message.error?.message ?? "query_graph failed"),
          { error: message.error?.error ?? "INVALID_SQL" },
        );
        if (message.error?.stack) err.stack = message.error.stack;
        reject(err);
      });
    });
    // Derive the child's SQLite busy_timeout from the outer kill-timeout with
    // headroom, rather than a fixed 5000ms. A hardcoded value equal to the
    // default timeout let a lock-contended query burn its entire budget
    // waiting on the lock, leaving no time to run+serialize once it cleared —
    // the parent SIGTERMs the child right as it would have succeeded. Reserve
    // ~1s (but always allow at least 1s of waiting) so a query that gets the
    // lock still has time to finish before the outer timer fires. See #254 review.
    const busyTimeoutMs = Math.max(1000, opts.timeoutMs - 1000);
    child.stdin.end(JSON.stringify({ dbPath, sql, params, byteBudget: opts.byteBudget, busyTimeoutMs }));
  });
}

export async function queryGraph(
  vaultRoot: string,
  sql: string,
  params?: unknown[],
  opts?: { limit?: number; offset?: number }
): Promise<QueryGraphResult> {
  // Strip trailing semicolon(s) + whitespace before either guard or wrap.
  // The subquery wrap below produces invalid SQL if the caller_sql ends in a
  // semicolon (`SELECT * FROM (SELECT 1;) ...`); accept the trailing `;` as a
  // common ergonomic affordance and remove it. Multi-statement input is still
  // rejected by `better-sqlite3.prepare()`.
  const trimmed = sql.trim().replace(/;+\s*$/, "");
  // trimStart() after masking: a leading SQL comment (e.g. an LLM's reasoning
  // `-- ...` line) is blanked to spaces by the masker, which would otherwise
  // push the SELECT/WITH keyword off the `^` anchor and get the query wrongly
  // rejected as non-SELECT. The blocked-keyword scan below is unanchored, so
  // trimming doesn't affect it. See #222.
  const guardSql = maskSqlLiteralsAndComments(trimmed).trimStart();
  // REPLACE INTO is SQLite's INSERT OR REPLACE alias: it rides a CTE prefix
  // (`WITH x AS (...) REPLACE INTO docs ...`) and carries no FROM/JOIN, so
  // nothing else here catches it. The required `INTO` matters — bare REPLACE
  // is the scalar string function (`SELECT REPLACE(title, 'a', 'b')`) and
  // must stay allowed. Mirrors Python _validate_sql (#305/#313); without
  // this the readonly child still refuses the write, but the caller gets a
  // confusing internal error instead of the clean INVALID_SQL.
  if (
    !guardSql.match(/^(SELECT|WITH)\b/i) ||
    guardSql.match(/\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE)\b/i) ||
    guardSql.match(/\bREPLACE\s+INTO\b/i)
  ) {
    // Return a ToolError result rather than throwing a plain object.
    // Throwing non-Error objects loses stack traces and breaks instanceof checks
    // in callers. The tools.ts normalizeError handler then serialises this cleanly.
    throw Object.assign(
      new Error("Only SELECT and WITH queries are allowed"),
      { error: "INVALID_SQL" }
    );
  }

  // Subquery-wrap pagination (spec: "query_graph cursor wrapping").
  // Server-controlled outer LIMIT/OFFSET ride on the caller's SQL. The
  // caller's inner LIMIT/ORDER BY/OFFSET stay verbatim — a caller passing
  // `SELECT * FROM docs LIMIT 5` gets exactly 5 rows; a caller passing
  // `ORDER BY date DESC` gets server-paginated results in date order.
  // No regex on caller_sql for LIMIT detection — the subquery wrap is a
  // single deterministic rewrite with no comment/CTE/UNION edge cases.
  //
  // Cap is best-effort, not a security boundary. A caller can construct
  // pathological SQL (e.g. `SELECT * FROM docs) AS x --`) that closes the
  // wrap's subquery early and comments out the trailing `LIMIT ? OFFSET ?`.
  // In every such case better-sqlite3 surfaces a clean parse/bind error
  // (the wrap suffix's `?` placeholders no longer have anywhere to bind), so
  // the worst outcome is INVALID_SQL — never silently-unbounded rows. The
  // vault DB is already fully readable via SELECT; the wrap exists to bound
  // typical-call context burn, not to defend against adversarial callers.
  // Regression tests live in `tests/query-graph-tool.test.ts` under
  // "subquery wrap is structurally safe against comment-escape attempts".
  const limit = opts?.limit ?? 100;
  const offset = opts?.offset ?? 0;
  const wrappedSql = `SELECT * FROM (${trimmed}) AS user_query LIMIT ? OFFSET ?`;
  const allParams = [...(params ?? []), limit, offset];
  const timeoutMs = positiveIntEnv("SCHIST_QUERY_GRAPH_TIMEOUT_MS", QUERY_GRAPH_DEFAULT_TIMEOUT_MS);
  const byteBudget = positiveIntEnv("SCHIST_QUERY_GRAPH_BYTE_BUDGET", QUERY_GRAPH_DEFAULT_BYTE_BUDGET);

  ensureSchemaCurrent(vaultRoot);
  const dbPath = path.join(vaultRoot, ".schist", "schist.db");
  return runQueryGraphChild(dbPath, wrappedSql, allParams, { timeoutMs, byteBudget });
}

export function getContext(
  vaultRoot: string,
  depth: "minimal" | "standard" | "full" = "standard"
): object {
  const db = openDb(vaultRoot);
  try {
    const noteCount = (db.prepare("SELECT COUNT(*) as c FROM docs").get() as Record<string, number>).c;
    const conceptCount = (db.prepare("SELECT COUNT(*) as c FROM concepts").get() as Record<string, number>).c;
    const edgeCount = (db.prepare("SELECT COUNT(*) as c FROM edges").get() as Record<string, number>).c;

    if (depth === "minimal") {
      return { noteCount, conceptCount, edgeCount };
    }

    const recent = db
      .prepare("SELECT id, title, date, status FROM docs ORDER BY date DESC, id ASC LIMIT 10")
      .all() as Record<string, unknown>[];

    const aliasCol = hasConceptAliases(db) ? `, ${ALIAS_OF_SUBQUERY} as aliasOf` : "";
    const hotConcepts = (db
      .prepare(`
        SELECT c.slug, c.title, COUNT(e.id) as edgeCount${aliasCol}
        FROM concepts c
        LEFT JOIN edges e ON ${conceptEdgeJoinCondition("e", "c")}
        GROUP BY c.slug
        ORDER BY edgeCount DESC
        LIMIT 10
      `)
      .all() as Record<string, unknown>[])
      // Keep aliasOf only where set: a duplicate showing up hot is the signal
      // agents should consolidate onto the canonical (#489).
      .map((row) => {
        if (row.aliasOf == null) delete row.aliasOf;
        return row;
      });

    const result: Record<string, unknown> = {
      vault: { path: vaultRoot, noteCount, conceptCount, edgeCount },
      recent,
      hotConcepts,
    };

    if (depth === "full") {
      const allTags = db
        .prepare("SELECT tags FROM docs WHERE tags IS NOT NULL")
        .all() as Record<string, string>[];
      const tagCounts: Record<string, number> = {};
      for (const row of allTags) {
        const tags: string[] = JSON.parse(row.tags ?? "[]");
        for (const tag of tags) {
          tagCounts[tag] = (tagCounts[tag] ?? 0) + 1;
        }
      }
      result.tagCloud = Object.entries(tagCounts)
        .sort((a, b) => b[1] - a[1])
        .slice(0, 30)
        .map(([tag, count]) => ({ tag, count }));
    }

    return result;
  } finally {
    db.close();
  }
}

// ── Memory V2 — agent-state.db (separate from schist.db) ──────────────────

const MEMORY_SCHEMA = `
CREATE TABLE IF NOT EXISTS agent_memory (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  owner        TEXT NOT NULL,
  date         TEXT NOT NULL,
  entry_type   TEXT NOT NULL CHECK(entry_type IN ('decision','lesson','blocker','completion','observation')),
  content      TEXT NOT NULL,
  tags         TEXT,
  related_doc  TEXT,
  source_ref   TEXT,
  confidence   TEXT NOT NULL DEFAULT 'medium' CHECK(confidence IN ('low','medium','high')),
  created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE VIRTUAL TABLE IF NOT EXISTS agent_memory_fts USING fts5(owner, entry_type, content, tags, content='agent_memory', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS agent_memory_ai AFTER INSERT ON agent_memory BEGIN
  INSERT INTO agent_memory_fts(rowid, owner, entry_type, content, tags)
  VALUES (new.id, new.owner, new.entry_type, new.content, new.tags);
END;
CREATE TRIGGER IF NOT EXISTS agent_memory_ad AFTER DELETE ON agent_memory BEGIN
  INSERT INTO agent_memory_fts(agent_memory_fts, rowid, owner, entry_type, content, tags)
  VALUES ('delete', old.id, old.owner, old.entry_type, old.content, old.tags);
END;
CREATE TABLE IF NOT EXISTS agent_state (
  key        TEXT PRIMARY KEY,
  value      TEXT NOT NULL,
  owner      TEXT NOT NULL,
  updated_at TEXT NOT NULL DEFAULT (datetime('now')),
  ttl_hours  INTEGER DEFAULT NULL
);
`;

/**
 * Canonical home of the cross-project memory DB. `.schist/` matches the
 * per-vault metadata directory name, so every path schist owns reads as
 * schist's. Kept in sync with cli/schist/doctor.py's mirror by the
 * memory-db path drift test.
 */
export const MEMORY_DB_RELPATH = [".schist", "memory", "agent-state.db"] as const;

/**
 * Pre-#565 home. `.openclaw` is not a schist directory and never was — the
 * name came in with the memory-v2 slice (#340/#349) and nothing else on a
 * spoke writes there. New installs must never create it; deployments that
 * already have it keep working from it until migrated, because the
 * alternative is 250+ recorded lessons silently becoming invisible the
 * moment the server is upgraded. `check_memory_db_path` reports the
 * migration; doctor's remedy is a `.backup` to a temp name plus an atomic
 * rename, so the canonical path never appears half-written to a concurrent
 * reader and no -wal/-shm has to be moved as a unit (a stray -wal beside a
 * moved DB is replayed into it — corruption that passes integrity_check).
 */
export const LEGACY_MEMORY_DB_RELPATH = [".openclaw", "memory", "agent-state.db"] as const;

/**
 * `homeDir` is an explicit seam for tests: os.homedir() does not follow a
 * reassigned process.env.HOME under jest, and mocking a namespace import
 * under ESM is worse than passing the one value the function needs.
 * Production callers never pass it.
 */
export function memoryDbPath(homeDir: string = os.homedir()): string {
  // `?.trim() ||`, not `??`: an exported-but-empty SCHIST_MEMORY_DB used to
  // reach `new Database("")` and throw. Empty means unset, as it does for
  // SCHIST_BIN in tools.ts.
  const override = process.env.SCHIST_MEMORY_DB?.trim();
  if (override) return override;

  const canonical = path.join(homeDir, ...MEMORY_DB_RELPATH);
  if (fs.existsSync(canonical)) return canonical;

  // Only fall back when the legacy file actually exists. Resolution by
  // absence is safe in exactly this direction: a missing canonical file on a
  // fresh install must be CREATED at the canonical path, never at the legacy
  // one, so the legacy path can only ever be inherited, never introduced.
  const legacy = path.join(homeDir, ...LEGACY_MEMORY_DB_RELPATH);
  if (fs.existsSync(legacy)) return legacy;

  return canonical;
}

/** Drop the permission bits of a memory DB file that are not in `keep`; none
 * is ever added, so a read-only file stays read-only. Best effort: a missing
 * file or one owned by someone else must not break the memory tools. */
function restrictMode(file: string, keep: number): void {
  try {
    fs.chmodSync(file, fs.statSync(file).mode & keep);
  } catch {
    // Not there, or not ours to change.
  }
}

/** `file` with every symlink resolved; parts that do not exist yet are kept. */
function realLocation(file: string): string {
  try {
    return fs.realpathSync(file);
  } catch {
    const parent = path.dirname(file);
    return parent === file ? file : path.join(realLocation(parent), path.basename(file));
  }
}

/** True when a resolved path is the default or legacy DB itself, not merely
 * reached through it. The home directory may have two spellings. */
function isDefaultMemoryDb(real: string): boolean {
  const home = realLocation(os.homedir());
  return [MEMORY_DB_RELPATH, LEGACY_MEMORY_DB_RELPATH]
    .some((relPath) => real === path.join(home, ...relPath));
}

function openMemoryDb(): Database.Database {
  const dbPath = memoryDbPath();
  const dir = path.dirname(dbPath);
  // A DB at a default path is private to its owner. One anywhere else may be
  // group-shared on purpose, so only access for others is withheld there.
  // The mode applies only to directories created here; existing ones are left.
  if (!fs.existsSync(dir)) {
    const mode = isDefaultMemoryDb(realLocation(dbPath)) ? 0o700 : 0o770;
    fs.mkdirSync(dir, { recursive: true, mode });
  }
  const db = new Database(dbPath);
  // Resolved again now the file exists, so a symlink is followed: SQLite puts
  // -wal and -shm beside the real file.
  const real = realLocation(dbPath);
  const keep = isDefaultMemoryDb(real) ? 0o600 : 0o770;
  // Before the WAL pragma: SQLite gives a new -wal and -shm the DB's mode.
  for (const suffix of ["", "-wal", "-shm"]) restrictMode(real + suffix, keep);
  db.pragma("journal_mode = WAL");
  db.pragma("busy_timeout = 5000");
  db.exec(MEMORY_SCHEMA);
  return db;
}

function getTeamStateOwner(): string | null {
  const value = process.env.SCHIST_TEAM_OWNER?.trim();
  return value || null;
}

/** Validate agent_state key namespace. */
function assertKeyPrefix(key: string, owner: string): void {
  const keyPrefix = key.split(".")[0];
  if (keyPrefix !== owner && keyPrefix !== "team") {
    throw Object.assign(new Error(`agent_state: key '${key}' prefix must match owner '${owner}'`), { error: "VALIDATION_ERROR" });
  }
  if (keyPrefix === "team") {
    const teamOwner = getTeamStateOwner();
    if (!teamOwner) {
      throw Object.assign(new Error("agent_state: team.* keys require SCHIST_TEAM_OWNER to be configured"), { error: "VALIDATION_ERROR" });
    }
    if (owner !== teamOwner) {
      throw Object.assign(new Error("agent_state: team.* keys require owner to match SCHIST_TEAM_OWNER"), { error: "VALIDATION_ERROR" });
    }
  }
}

export function addMemory(entry: {
  owner: string;
  date?: string;
  entry_type: string;
  content: string;
  tags?: string[];
  related_doc?: string;
  source_ref?: string;
  confidence?: string;
}): { id: number; created_at: string; db: string } {
  validateOwner(entry.owner);
  const db = openMemoryDb();
  try {
    const date = entry.date ?? new Date().toISOString().split("T")[0];
    const tags = entry.tags ? JSON.stringify(entry.tags) : null;
    const confidence = entry.confidence ?? "medium";
    const stmt = db.prepare(`
      INSERT INTO agent_memory (owner, date, entry_type, content, tags, related_doc, source_ref, confidence)
      VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    `);
    const result = stmt.run(entry.owner, date, entry.entry_type, entry.content, tags,
      entry.related_doc ?? null, entry.source_ref ?? null, confidence);
    const row = db.prepare("SELECT created_at FROM agent_memory WHERE id = ?").get(result.lastInsertRowid) as { created_at: string };
    // Report WHERE the entry landed (#564). memoryDbPath() derives from
    // os.homedir(), and a sandboxed client (Claude Science) is handed a
    // remapped $HOME — so it writes to a private DB nothing else on the
    // machine can read, with ids restarting at 1, and neither side errors. An
    // agent that falls back to add_memory because a vault write was blocked
    // then reports the content as "captured" when it is reachable only from
    // inside that sandbox. Returning the path is what makes that visible at
    // the moment it matters, without doctor having to know any product's
    // internal directory layout.
    return { id: result.lastInsertRowid as number, created_at: row.created_at, db: memoryDbPath() };
  } finally {
    db.close();
  }
}

/**
 * Why a multi-term memory search returned nothing (#563).
 *
 * sanitizeFtsQuery quotes EVERY whitespace-separated term and joins them,
 * which FTS5 reads as an implicit AND of phrases. There is no OR and no
 * partial-match ranking, so one term absent from the corpus zeroes the whole
 * query: `dyad reliability` returned 4 rows and `dyad reliability run-blocked`
 * returned 0. An agent used exactly that to check whether its own writes had
 * landed, read the 0 as "nothing was ever written", and recorded a false
 * lesson (blaming hyphen tokenization, which works fine). A bare 0 cannot
 * distinguish "your terms are too narrow" from "the store is empty", and
 * those call for opposite responses — so say which one it is.
 *
 * Runs only on an empty first page of a multi-term query: at most one extra
 * COUNT per term plus one for the corpus, on a result set already known to be
 * empty. Never throws — a diagnostic that can fail the call it explains would
 * be worse than no diagnostic.
 */
export function diagnoseZeroHits(opts: {
  query: string;
  owner?: string;
  entry_type?: string;
  date_from?: string;
  date_to?: string;
}): {
  terms: { term: string; count: number }[];
  totalUnderFilters: number;
  truncatedTerms: number;
} | null {
  const terms = opts.query.split(/\s+/).filter(Boolean);
  if (terms.length < 2) return null;
  // One COUNT per term, and the query string is caller-supplied: a 200-term
  // query would otherwise fan out to 200 scans on a result set already known
  // to be empty. The AND semantics mean any single zero already explains the
  // result, so the first terms are enough.
  const MAX_DIAGNOSED_TERMS = 12;
  const diagnosed = terms.slice(0, MAX_DIAGNOSED_TERMS);
  let db: Database.Database | undefined;
  try {
    db = openMemoryDb();
    const filters: string[] = [];
    const filterParams: unknown[] = [];
    if (opts.owner) { filters.push("m.owner = ?"); filterParams.push(opts.owner); }
    if (opts.entry_type) { filters.push("m.entry_type = ?"); filterParams.push(opts.entry_type); }
    if (opts.date_from) { filters.push("m.date >= ?"); filterParams.push(opts.date_from); }
    if (opts.date_to) { filters.push("m.date <= ?"); filterParams.push(opts.date_to); }
    const filterSql = filters.length ? ` AND ${filters.join(" AND ")}` : "";

    const perTerm = diagnosed.map(term => {
      const row = db!.prepare(
        `SELECT count(*) AS n FROM agent_memory_fts f JOIN agent_memory m ON m.id = f.rowid
         WHERE agent_memory_fts MATCH ?${filterSql}`
      ).get(sanitizeFtsQuery(term), ...filterParams) as { n: number };
      return { term, count: row?.n ?? 0 };
    });

    const totalRow = db.prepare(
      `SELECT count(*) AS n FROM agent_memory m WHERE 1=1${filterSql}`
    ).get(...filterParams) as { n: number };

    return {
      terms: perTerm,
      totalUnderFilters: totalRow?.n ?? 0,
      // Say so when the term list was capped. A diagnostic that silently
      // reports on 12 of 40 terms reads as "these are all the terms".
      truncatedTerms: terms.length - diagnosed.length,
    };
  } catch {
    return null;
  } finally {
    db?.close();
  }
}


export function searchMemory(opts: {
  query?: string;
  owner?: string;
  entry_type?: string;
  date_from?: string;
  date_to?: string;
  limit?: number;
  offset?: number;
}): MemoryEntry[] {
  const db = openMemoryDb();
  try {
    const limit = opts.limit ?? 50;
    const offset = opts.offset ?? 0;
    const params: unknown[] = [];

    let useFts = false;
    if (opts.query) {
      useFts = true;
    }

    if (useFts) {
      let sql = `
        SELECT m.id, m.owner, m.date, m.entry_type, m.content, m.tags,
               m.related_doc, m.source_ref, m.confidence, m.created_at
        FROM agent_memory_fts f
        JOIN agent_memory m ON m.id = f.rowid
        WHERE agent_memory_fts MATCH ?
      `;
      params.push(sanitizeFtsQuery(opts.query!));
      if (opts.owner) { sql += " AND m.owner = ?"; params.push(opts.owner); }
      if (opts.entry_type) { sql += " AND m.entry_type = ?"; params.push(opts.entry_type); }
      if (opts.date_from) { sql += " AND m.date >= ?"; params.push(opts.date_from); }
      if (opts.date_to) { sql += " AND m.date <= ?"; params.push(opts.date_to); }
      // id ASC tiebreaker — required for OFFSET pagination stability when bm25 ties.
      sql += " ORDER BY bm25(agent_memory_fts), m.id ASC LIMIT ? OFFSET ?";
      params.push(limit, offset);
      const rows = db.prepare(sql).all(...params) as Record<string, unknown>[];
      return rows.map(rowToMemoryEntry);
    } else {
      let sql = "SELECT * FROM agent_memory WHERE 1=1";
      if (opts.owner) { sql += " AND owner = ?"; params.push(opts.owner); }
      if (opts.entry_type) { sql += " AND entry_type = ?"; params.push(opts.entry_type); }
      if (opts.date_from) { sql += " AND date >= ?"; params.push(opts.date_from); }
      if (opts.date_to) { sql += " AND date <= ?"; params.push(opts.date_to); }
      // id ASC tiebreaker — required for OFFSET pagination stability when created_at ties.
      sql += " ORDER BY created_at DESC, id ASC LIMIT ? OFFSET ?";
      params.push(limit, offset);
      const rows = db.prepare(sql).all(...params) as Record<string, unknown>[];
      return rows.map(rowToMemoryEntry);
    }
  } finally {
    db.close();
  }
}

/** Default entry count for get_context's recentMemory block (D4). */
export const RECENT_MEMORY_DEFAULT_LIMIT = 5;

// SQL-side content bound for getRecentMemory. The tool layer snippets to 100
// code points, but snippetContent spreads the WHOLE string into a code-point
// array first — a hostile or accidental multi-hundred-MB row would be loaded
// and spread before any truncation. Bounding in the SELECT keeps untrusted
// row size out of process memory entirely; 400 chars is ample headroom over
// the 100-cp snippet.
const RECENT_MEMORY_CONTENT_SQL_BOUND = 400;

/**
 * The owner's most recent agent_memory entries, for get_context's
 * recentMemory block (slice C, docs/data-model.md D4). Unlike every other
 * memory function this must NEVER create or heal the DB (readonly +
 * fileMustExist — a vault context read should not scaffold ~/.openclaw/)
 * and NEVER throws on availability problems: a missing file, unreadable
 * file, non-database file, and a DB without the agent_memory table all
 * return null so the caller degrades to an absent block. A reachable but
 * empty table returns [] — "memory works, nothing recorded yet" is
 * deliberately distinct from "memory unavailable". Newest first:
 * created_at DESC with an id DESC tiebreaker (searchMemory's id ASC is a
 * pagination-stability choice; recency wants the later insert first).
 *
 * Rows are treated as UNTRUSTED: the memory DB is a shared per-machine
 * file that other software can write, and rows may predate add_memory's
 * related_doc validation. So content is bounded in the SQL itself (see
 * RECENT_MEMORY_CONTENT_SQL_BOUND) and related_doc values failing the
 * shared note-id shape rule are omitted at read time — legacy junk and
 * DB-planted lures never reach get_context consumers. The shape check is
 * pure string work: no vault access, fuel-station independence intact.
 */
export function getRecentMemory(
  owner: string,
  limit: number = RECENT_MEMORY_DEFAULT_LIMIT
): RecentMemoryEntry[] | null {
  let db: Database.Database;
  try {
    db = new Database(memoryDbPath(), { readonly: true, fileMustExist: true });
  } catch {
    return null;
  }
  try {
    // Match openMemoryDb's lock patience — a writer holding the DB for a
    // moment should delay this read, not blank the block.
    db.pragma("busy_timeout = 5000");
    const rows = db.prepare(`
      SELECT id, date, entry_type,
             substr(content, 1, ${RECENT_MEMORY_CONTENT_SQL_BOUND}) AS content,
             related_doc
      FROM agent_memory
      WHERE owner = ?
      ORDER BY created_at DESC, id DESC
      LIMIT ?
    `).all(owner, limit) as Record<string, unknown>[];
    return rows.map((row) => {
      const relatedDoc = row.related_doc;
      const relatedDocOk =
        typeof relatedDoc === "string" &&
        relatedDoc.length > 0 &&
        noteIdShapeError(relatedDoc) === null;
      return {
        id: row.id as number,
        date: row.date as string,
        entry_type: row.entry_type as RecentMemoryEntry["entry_type"],
        content: row.content as string,
        ...(relatedDocOk ? { related_doc: relatedDoc } : {}),
      };
    });
  } catch {
    return null;
  } finally {
    db.close();
  }
}

function rowToMemoryEntry(row: Record<string, unknown>): MemoryEntry {
  // Rows are UNTRUSTED, same as getRecentMemory above: the memory DB is a
  // shared per-machine file that other software can write, and rows may
  // predate add_memory's related_doc validation. Apply the same read-time
  // shape guard so search_memory and get_context present one consistent view
  // of the same entry — a malformed back-reference (".git/config", "../x.md")
  // is omitted, never returned verbatim.
  const relatedDoc = row.related_doc;
  const relatedDocOk =
    typeof relatedDoc === "string" &&
    relatedDoc.length > 0 &&
    noteIdShapeError(relatedDoc) === null;
  return {
    id: row.id as number,
    owner: row.owner as string,
    date: row.date as string,
    entry_type: row.entry_type as MemoryEntry["entry_type"],
    content: row.content as string,
    tags: row.tags ? JSON.parse(row.tags as string) : [],
    ...(relatedDocOk ? { related_doc: relatedDoc } : {}),
    source_ref: row.source_ref == null ? undefined : (row.source_ref as string),
    confidence: row.confidence as MemoryEntry["confidence"],
    created_at: row.created_at as string,
  };
}

/** Drop expired agent_state rows: all of them, or the one a call is about to touch. */
function purgeExpiredState(db: Database.Database, key?: string): void {
  db.prepare(`DELETE FROM agent_state WHERE ttl_hours IS NOT NULL AND
    datetime(updated_at, '+' || ttl_hours || ' hours') < datetime('now')
    ${key === undefined ? "" : "AND key = ?"}`).run(...(key === undefined ? [] : [key]));
}

export function getAgentState(key: string): AgentStateEntry | null {
  const db = openMemoryDb();
  try {
    purgeExpiredState(db);
    const row = db.prepare("SELECT * FROM agent_state WHERE key = ?").get(key) as Record<string, unknown> | undefined;
    if (!row) return null;
    return {
      key: row.key as string,
      value: JSON.parse(row.value as string),
      owner: row.owner as string,
      updated_at: row.updated_at as string,
      ttl_hours: row.ttl_hours as number | null,
    };
  } finally {
    db.close();
  }
}

export function setAgentState(key: string, value: unknown, owner: string, ttl_hours?: number): { key: string; updated_at: string } {
  validateOwner(owner);
  assertKeyPrefix(key, owner);
  const db = openMemoryDb();
  try {
    // An expired row must not keep its old owner's claim on the key.
    purgeExpiredState(db, key);
    const row = db.prepare(`
      INSERT INTO agent_state (key, value, owner, ttl_hours)
      VALUES (?, ?, ?, ?)
      ON CONFLICT(key) DO UPDATE SET value=excluded.value,
        ttl_hours=excluded.ttl_hours, updated_at=datetime('now')
      WHERE agent_state.owner = excluded.owner
      RETURNING updated_at
    `).get(key, JSON.stringify(value), owner, ttl_hours ?? null) as { updated_at: string } | undefined;
    if (!row) {
      const existing = db.prepare("SELECT owner FROM agent_state WHERE key = ?").get(key) as { owner: string } | undefined;
      if (existing && existing.owner !== owner) {
        throw Object.assign(new Error("Cannot overwrite state key owned by another agent"), { error: "OWNERSHIP_ERROR" });
      }
      throw new Error("Failed to set agent state");
    }
    return { key, updated_at: row.updated_at };
  } finally {
    db.close();
  }
}

export function deleteAgentState(key: string, owner: string): { deleted: boolean } {
  validateOwner(owner);
  assertKeyPrefix(key, owner);
  const db = openMemoryDb();
  try {
    purgeExpiredState(db, key);
    const result = db.prepare("DELETE FROM agent_state WHERE key = ? AND owner = ?").run(key, owner);
    return { deleted: result.changes > 0 };
  } finally {
    db.close();
  }
}

// ── Concept-alias tools (use schist.db) ───────────────────────────────────

export function addConceptAlias(
  vaultRoot: string,
  duplicate_slug: string,
  canonical_slug: string,
  reason: string | undefined,
  created_by: string
): ConceptAlias {
  validateOwner(created_by);
  if (duplicate_slug === canonical_slug) {
    // tools.ts rejects this before we're called; kept here too because this
    // function is exported API and a self-row would loop any resolver (#490).
    throw Object.assign(
      new Error("duplicate_slug and canonical_slug must be different slugs"),
      { error: "VALIDATION_ERROR" }
    );
  }
  const db = openDb(vaultRoot, { readonly: false });
  try {
    // Everything below runs in one IMMEDIATE transaction so the guards check
    // the same state the write lands on (write-guard rule: validate on the
    // same side of the lock as the mutation). Deferred BEGIN would read a
    // WAL snapshot and fail SQLITE_BUSY_SNAPSHOT — untouched by busy_timeout
    // — if another process (second MCP server, ingest) commits between the
    // guard reads and the write; BEGIN IMMEDIATE takes the write lock up
    // front so contention waits in busy_timeout instead.
    const result = db.transaction((): ConceptAlias => {
      // Both slugs must exist in the index (#481). FK enforcement would also
      // reject, but with a bare "FOREIGN KEY constraint failed" that doesn't
      // say which slug is missing or what to do about it.
      const conceptExists = db.prepare("SELECT 1 FROM concepts WHERE slug = ?");
      const missing = [duplicate_slug, canonical_slug].filter(
        (s) => !conceptExists.get(s)
      );
      if (missing.length > 0) {
        throw Object.assign(
          new Error(
            `concept slug(s) not in the index: ${missing.join(", ")} — ` +
            `create the concept first (create_concept) or wait for ingest ` +
            `to index it, otherwise the alias would be pruned on the next ingest`
          ),
          { error: "NOT_FOUND" }
        );
      }

      // The alias table is a flat forest (depth 1): a canonical is never
      // itself a duplicate, so readers resolve in a single hop and can't
      // loop (#495). Rows naming the target canonical as a duplicate are
      // therefore handled before the insert, in precedence order:
      //   1. legacy self-row (canon→canon, writable pre-#489): semantically
      //      void — sweep it and proceed, or the caller gets a rejection
      //      telling them to make the exact call that was just rejected;
      //   2. exact reverse of this request (canon→dup): the caller is
      //      deliberately flipping canonical direction — remove and proceed;
      //   3. anything else: the target is genuinely a duplicate of some
      //      other root — reject and point at that root (ORDER BY makes the
      //      named root deterministic on legacy multi-canonical rows).
      db.prepare(
        "DELETE FROM concept_aliases WHERE duplicate_slug = ? AND canonical_slug = ?"
      ).run(canonical_slug, canonical_slug);
      const reverse = db
        .prepare("SELECT 1 FROM concept_aliases WHERE duplicate_slug = ? AND canonical_slug = ?")
        .get(canonical_slug, duplicate_slug);
      if (reverse) {
        db.prepare("DELETE FROM concept_aliases WHERE duplicate_slug = ?")
          .run(canonical_slug);
      } else {
        const canonicalsRow = db
          .prepare(
            `SELECT canonical_slug FROM concept_aliases WHERE duplicate_slug = ?
             ORDER BY created_at DESC, canonical_slug ASC LIMIT 1`
          )
          .get(canonical_slug) as { canonical_slug: string } | undefined;
        if (canonicalsRow) {
          throw Object.assign(
            new Error(
              `canonical_slug '${canonical_slug}' is itself marked as a ` +
              `duplicate of '${canonicalsRow.canonical_slug}' — alias ` +
              `'${duplicate_slug}' to '${canonicalsRow.canonical_slug}' instead`
            ),
            { error: "VALIDATION_ERROR" }
          );
        }
      }

      // One canonical per duplicate: re-aliasing repoints rather than
      // accumulating a second canonical (which would make resolution
      // ambiguous). Surface what was replaced so the caller sees the repoint.
      const prior = db
        .prepare(
          "SELECT canonical_slug FROM concept_aliases WHERE duplicate_slug = ? AND canonical_slug <> ?"
        )
        .get(duplicate_slug, canonical_slug) as { canonical_slug: string } | undefined;
      if (prior) {
        db.prepare("DELETE FROM concept_aliases WHERE duplicate_slug = ?")
          .run(duplicate_slug);
      }

      // Flatten: anything that pointed AT the newly-demoted slug now points
      // at its canonical (a→b + new b→c ⇒ a→c), keeping the forest depth 1.
      const repointed = (db
        .prepare("SELECT duplicate_slug FROM concept_aliases WHERE canonical_slug = ?")
        .all(duplicate_slug) as { duplicate_slug: string }[])
        .map((r) => r.duplicate_slug);
      if (repointed.length > 0) {
        // OR REPLACE: if a legacy row already maps one of these duplicates to
        // the new canonical, the repoint collapses into it instead of failing
        // the (duplicate_slug, canonical_slug) primary key.
        db.prepare(
          "UPDATE OR REPLACE concept_aliases SET canonical_slug = ? WHERE canonical_slug = ?"
        ).run(canonical_slug, duplicate_slug);
      }

      db.prepare(`
        INSERT OR REPLACE INTO concept_aliases (duplicate_slug, canonical_slug, reason, created_by)
        VALUES (?, ?, ?, ?)
      `).run(duplicate_slug, canonical_slug, reason ?? null, created_by);
      const row = db.prepare("SELECT * FROM concept_aliases WHERE duplicate_slug = ? AND canonical_slug = ?")
        .get(duplicate_slug, canonical_slug) as Record<string, unknown>;
      const out: ConceptAlias = {
        duplicate_slug: row.duplicate_slug as string,
        canonical_slug: row.canonical_slug as string,
        created_by: row.created_by as string,
        created_at: row.created_at as string,
      };
      // reason is stored as SQL NULL when omitted and better-sqlite3 returns
      // null, which the output schema's `type: "string"` rejects; leave the
      // key off instead (#680).
      if (typeof row.reason === "string") out.reason = row.reason;
      if (prior) out.replaced_canonical = prior.canonical_slug;
      if (repointed.length > 0) out.repointed = repointed;
      return out;
    }).immediate();
    return result;
  } finally {
    db.close();
  }
}
