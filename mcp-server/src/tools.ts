// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import * as fs from "fs/promises";
import { readFileSync, constants as fsConstants } from "fs";
import * as path from "path";
import { fileURLToPath } from "url";
import { spawn } from "child_process";
import { load as yamlLoad } from "js-yaml";
import * as sqliteReader from "./sqlite-reader.js";
import { writeNote, rewriteNote, updateNote, deleteNote, writeMutex, vaultLockWaitMs } from "./git-writer.js";
import { withVaultLock, VaultLockTimeout, VaultLockFailed } from "./vault-lock.js";
import { PY_WHITESPACE, buildNote, buildConnectionLine, insertConnectionLine, parseNote, parseNoteForRewrite, frontmatterLength, hasNonYamlOpener, SLUG_WS_CHARS, containsLineBoundary, isRoundTrippableTarget, hasConnectionsHeading, trimConnectionWs, splitConnectionLines, normalizeNewlines, scanConnections, scanNoteConnections, connectionsProblemOf, verifyNoteConnections, isBlank, decodeNoteBytes, NoteDecodeError, ConnectionWriteError, FrontmatterSplitError, isIndexableConnectionType } from "./markdown-parser.js";
import type { Connection } from "./types.js";
import { validateOwner, resolveActiveOwner } from "./agent-identity.js";
import { isConceptDirName, noteIdShapeError } from "./note-id.js";
import type { VaultConfig, ToolError, SearchMemoryResponse, SearchNotesResponse, QueryGraphResponse, ListConceptsResponse, GetContextResponse, SyncRetryResponse, SyncStatusResponse, PushFailureClass, ComposeBriefResponse, Note, SearchResult } from "./types.js";
import { loadVaultAcl, canWrite, deriveScope, resolveAclIdentity } from "./vault-acl.js";
import {
  canonicalizeQueryHash,
  decodeCursor,
  issueCursor,
  recordIssued,
  checkRefusal,
  parseVerbose,
  logVerbose,
  noteHighFrequency,
  snippetContent,
} from "./protocol/index.js";

// ---------------------------------------------------------------------------
// Canonical directories — derived from cli/schist/default.yaml at runtime.
// Fail-open: if the file is unreadable, the baked-in mirror keeps the server
// running. A drift test in tests/tools.test.ts keeps the mirror in sync.
// ---------------------------------------------------------------------------

// Baked-in mirror of cli/schist/default.yaml's `directories:` values. Kept in
// sync by the `default.yaml drift detection` describe block in tests/tools.test.ts.
// Used when the canonical file is unreadable at startup (e.g. broken install)
// so the MCP server stays up — fail-open. Asymmetric with cli/schist/acl.py
// (rate_limit.py), which fails closed; see spec 2026-05-24-flatten-spoke-dirs.
export const DEFAULT_DIRECTORIES_FALLBACK = [
  "notes", "papers", "concepts",
  "research", "decisions", "ops", "projects", "logs",
] as const;

let _canonicalDirsCache: readonly string[] | null = null;

// Test-only: clear the canonical-directories cache so a test that simulates an
// unreadable default.yaml (fail-open → baked-in fallback) can't poison the
// cache for later tests in the same module. Mirrors resetSpokePushTrackerForTesting.
export function resetCanonicalDirsCacheForTesting(): void {
  _canonicalDirsCache = null;
}

function loadCanonicalDirectories(): readonly string[] {
  if (_canonicalDirsCache !== null) return _canonicalDirsCache;
  try {
    // tools.ts compiles to mcp-server/dist/tools.js; cli/schist/default.yaml
    // lives at <repo>/cli/schist/default.yaml. dist/ is one level under
    // mcp-server/, which is one level under the repo root, so:
    //   import.meta.url → file://<repo>/mcp-server/dist/tools.js
    //   __dirname        → <repo>/mcp-server/dist
    //   ../../           → <repo>
    const __dirname_here = path.dirname(fileURLToPath(import.meta.url));
    // NOTE: this relative path only resolves inside the monorepo tree
    // (mcp-server/dist → ../../cli/schist/default.yaml). If @schist/mcp-server
    // is ever published standalone to npm, cli/schist/ won't be present and
    // this read fails — at which point the fail-open path below uses the
    // baked-in DEFAULT_DIRECTORIES_FALLBACK. That degradation is correct, just
    // noisier (a stderr warning on every startup).
    const canonicalPath = path.resolve(__dirname_here, "..", "..", "cli", "schist", "default.yaml");
    const raw = yamlLoad(readFileSync(canonicalPath, "utf-8")) as Record<string, unknown>;
    const dirs = raw?.directories as Record<string, string> | undefined;
    if (dirs && typeof dirs === "object") {
      _canonicalDirsCache = Object.values(dirs).map((v) => v.replace(/\/$/, ""));
      return _canonicalDirsCache;
    }
    console.warn(
      `schist: cli/schist/default.yaml at ${canonicalPath} is missing the ` +
      `'directories:' mapping. Using baked-in fallback.`,
    );
  } catch (e) {
    const msg = e instanceof Error ? e.message : String(e);
    console.warn(
      `schist: cli/schist/default.yaml unreadable (${msg}); ` +
      `using baked-in fallback.`,
    );
  }
  _canonicalDirsCache = [...DEFAULT_DIRECTORIES_FALLBACK];
  return _canonicalDirsCache;
}

// #338: title slugs must be byte-identical across languages — the slug is
// embedded in the note id (filename), and cli/schist/markdown_io.py's slugify
// is the other producer. Native \s membership drifts between engines (see
// SLUG_WS_CHARS in markdown-parser.ts), so a title containing e.g. U+0085
// yielded note id `a-b` from Python but `ab` from TS. Both languages now use
// the explicit whitespace union; schema/title-slug-parity.json pins them.
const TITLE_NON_SLUG_RUN = new RegExp(`[^a-z0-9${SLUG_WS_CHARS}-]+`, "g");
const TITLE_WS_RUN = new RegExp(`[${SLUG_WS_CHARS}]+`, "g");

/** Linear edge-dash strip — index scan, never `^-+|-+$` (an anchored
 * alternated regex backtracks quadratically over interior runs; see
 * trimSlugWs). */
function trimDashes(value: string): string {
  let start = 0;
  let end = value.length;
  while (start < end && value[start] === "-") start++;
  while (end > start && value[end - 1] === "-") end--;
  return start === 0 && end === value.length ? value : value.slice(start, end);
}

/** @internal — exported for the schema/title-slug-parity.json fixture test.
 * Mirrors cli/schist/markdown_io.py's slugify byte-for-byte (#338). */
export function titleSlug(title: string): string {
  return trimDashes(
    title
      .toLowerCase()
      .replace(TITLE_NON_SLUG_RUN, "")
      .replace(TITLE_WS_RUN, "-")
      .replace(/-+/g, "-")
  );
}

function slugify(title: string): string {
  return titleSlug(title) || "untitled";
}

/** Returns the raw slug without the "untitled" fallback — used to detect empty-slug titles */
function rawSlug(title: string): string {
  return titleSlug(title);
}

function today(): string {
  return new Date().toISOString().split("T")[0];
}

/**
 * Validate a caller-supplied note id for the in-place edit tools (update_note,
 * delete_note). Unlike create_note — which BUILDS the path from a validated
 * `directory` + slug — these accept a full path, so the lexical vault-root
 * check is not enough: `.git/hooks/post-commit`, `.git/config`, and `.schist/*`
 * all resolve INSIDE the vault root. Writing there is arbitrary-file-write
 * (the post-commit hook path is RCE-on-next-commit). Constrain to a `.md` file
 * under a configured top-level directory, with no `..`, absolute path, or
 * dot-prefixed segment. The config-independent shape checks live in
 * `noteIdShapeError` (note-id.ts) so add_memory's related_doc validation
 * shares the exact same rule without needing vault config (D4). Returns a
 * ToolError to surface, or null when valid.
 */
function validateNoteId(id: string, config: VaultConfig): ToolError | null {
  if (typeof id !== "string" || id.length === 0) {
    return { error: "VALIDATION_ERROR", message: "Note id is required" };
  }
  const shapeProblem = noteIdShapeError(id);
  if (shapeProblem !== null) {
    return { error: "VALIDATION_ERROR", message: `Invalid note id: ${shapeProblem}` };
  }
  if (!config.directories.includes(id.split("/")[0])) {
    return {
      error: "VALIDATION_ERROR",
      message: `Note id must be under a configured directory. Allowed top-level: ${config.directories.join(", ")}`,
    };
  }
  return null;
}

/**
 * Validate add_memory's optional `related_doc` — defined (docs/data-model.md
 * D4) as "a vault note id (`notes/….md`)". SHAPE only, by design: memory is
 * the fuel station and must stay writable when the vault is unavailable, so
 * there is no FK, no existence check, and no vault-DB or filesystem access —
 * just the shared string rule from note-id.ts. Returns a ToolError naming
 * the parameter, or null when valid.
 */
function validateRelatedDoc(relatedDoc: unknown): ToolError | null {
  if (typeof relatedDoc !== "string" || relatedDoc.length === 0) {
    return {
      error: "VALIDATION_ERROR",
      message: "related_doc must be a non-empty string when provided (a vault note id like notes/topic.md)",
    };
  }
  const shapeProblem = noteIdShapeError(relatedDoc);
  if (shapeProblem !== null) {
    return {
      error: "VALIDATION_ERROR",
      message: `Invalid related_doc: ${shapeProblem}. Expected a vault note id like notes/topic.md (the note's existence is deliberately not checked).`,
    };
  }
  return null;
}

// Frontmatter keys update_note may patch. Deliberately excludes `scope` (would
// let a path-authorized caller spoof graph read-visibility, since ingest
// prefers frontmatter scope over the directory) and `source`/`source_agent`
// (provenance must not be forgeable). Mirrors the fields create_note controls.
// Pinned by schema/frontmatter-contract.json (#130 slice A) — extend the
// contract (and its Python conformance test) when adding a key here.
/** @internal — exported for the schema/frontmatter-contract.json conformance test. */
export const PATCHABLE_FRONTMATTER_KEYS = new Set([
  "title", "date", "status", "tags", "concepts", "confidence", "file_ref",
]);

function validateNonEmptyStringArray(value: unknown, label: string): ToolError | null {
  if (!Array.isArray(value) || value.some((v) => typeof v !== "string" || !v.trim())) {
    return { error: "VALIDATION_ERROR", message: `${label} must be an array of non-empty strings` };
  }
  return null;
}

function normalizeTag(value: string): string {
  return value.trim().replace(/^#+/, "").trim();
}

function validateTags(value: unknown, label: string): ToolError | null {
  if (!Array.isArray(value) || value.some((v) => typeof v !== "string" || !normalizeTag(v))) {
    return { error: "VALIDATION_ERROR", message: `${label} must be an array of non-empty tags` };
  }
  return null;
}

function normalizeTags(value: string[]): string[] {
  return value.map(normalizeTag);
}

/**
 * Validate update_note's frontmatter_patch against the allowlist + per-key
 * types. A `null` value (delete-the-key) is always allowed. Rejects unknown
 * keys (notably `scope`/`source`/`source_agent`) and wrong types that would
 * either silently corrupt the note or, worse, be reinterpreted by ingest
 * (e.g. tags must stay a string array). Returns a ToolError or null.
 */
function validateFrontmatterPatch(
  patch: Record<string, unknown> | undefined,
  config: VaultConfig
): ToolError | null {
  if (patch === undefined) return null;
  for (const [key, value] of Object.entries(patch)) {
    if (!PATCHABLE_FRONTMATTER_KEYS.has(key)) {
      return {
        error: "VALIDATION_ERROR",
        message: `frontmatter_patch key '${key}' is not patchable. Allowed: ${[...PATCHABLE_FRONTMATTER_KEYS].join(", ")}.`,
      };
    }
    if (value === null) continue; // null = delete the key
    if (key === "tags") {
      const tagsError = validateTags(value, "frontmatter_patch.tags");
      if (tagsError !== null) return tagsError;
    } else if (key === "concepts") {
      const arrayError = validateNonEmptyStringArray(value, `frontmatter_patch.${key}`);
      if (arrayError !== null) return arrayError;
    } else if (key === "confidence") {
      if (!["low", "medium", "high"].includes(value as string)) {
        return { error: "VALIDATION_ERROR", message: `confidence must be one of: low, medium, high (got "${value}")` };
      }
    } else if (key === "status") {
      if (typeof value !== "string") {
        return { error: "VALIDATION_ERROR", message: "frontmatter_patch.status must be a string" };
      }
      if (!config.statuses.includes(value)) {
        return { error: "VALIDATION_ERROR", message: `status must be one of: ${config.statuses.join(", ")} (got "${value}")` };
      }
    } else if (typeof value !== "string") {
      return { error: "VALIDATION_ERROR", message: `frontmatter_patch.${key} must be a string` };
    }
  }
  return null;
}

/**
 * True when `relPath` resolves (after following symlinks) to a path inside the
 * vault root. validateNoteId and the lexical path guards are string-only, so a
 * tracked symlink inside a note directory could redirect a write outside the
 * vault (arbitrary-file-write / RCE-on-next-commit). This compares real paths.
 * The vault root itself may legitimately be a symlink (env vars often point at
 * one), so both sides are realpath-resolved before comparison. Returns false on
 * any resolution error — callers run this only after confirming the target
 * exists, so a failure means the path is suspect. #119.
 */
async function resolvesInsideVault(vaultRoot: string, relPath: string, propagateError = false): Promise<boolean> {
  try {
    const realRoot = await fs.realpath(vaultRoot);
    const realTarget = await fs.realpath(path.join(vaultRoot, relPath));
    return realTarget === realRoot || realTarget.startsWith(realRoot + path.sep);
  } catch (e) {
    if (propagateError) throw e;
    return false;
  }
}

/**
 * Normalise any caught value into a plain ToolError object so that
 * JSON.stringify always produces { error, message } — Error.message is
 * non-enumerable and would otherwise be silently dropped.
 */
/**
 * Read a note file the way ingest does: strict UTF-8 (an invalid byte throws
 * NoteDecodeError, as Python's read_text raises and ingest skips the note),
 * with CRLF and CR turned into LF (text-mode read_text). Every path that
 * reads a note's frontmatter or connections goes through this.
 */
export async function readNoteText(filePath: string): Promise<string> {
  return decodeNoteBytes(await fs.readFile(filePath), path.basename(filePath));
}

/** The warning a tool returns when the connection rule indexes no edges
 * from a note that has a `## Connections` heading. */
function connectionsWarning(problem: { line: number; reason: string } | null): string | undefined {
  if (problem === null) return undefined;
  return (
    `no connections are indexed from this note: line ${problem.line}: ${problem.reason}. ` +
    "The connection rule reads a ## Connections section only when the note holds Markdown " +
    "it follows exactly; see schema/SCHEMA.md."
  );
}

function normalizeError(e: unknown, fallbackCode = "GIT_ERROR"): ToolError {
  // Already a plain ToolError shape (thrown by git-writer / assertPathSafe)
  if (
    e !== null &&
    typeof e === "object" &&
    "error" in e &&
    "message" in e &&
    typeof (e as Record<string, unknown>).error === "string"
  ) {
    const te = e as Record<string, unknown>;
    return { error: te.error as string, message: te.message as string, details: te.details };
  }
  // Real Error instance — .message is non-enumerable, must be lifted explicitly
  if (e instanceof Error) {
    const extra = e as Error & { error?: string };
    return {
      error: extra.error ?? fallbackCode,
      message: e.message,
      details: { stack: e.stack },
    };
  }
  return { error: fallbackCode, message: String(e) };
}

export async function loadVaultConfig(vaultRoot: string): Promise<VaultConfig> {
  const configPath = path.join(vaultRoot, "schist.yaml");
  const content = await fs.readFile(configPath, "utf-8");

  // Use js-yaml instead of hand-rolled regexes: handles inline comments,
  // quoted strings with ":", multiline values, and all valid YAML.
  const raw = yamlLoad(content) as Record<string, unknown>;

  const getString = (key: string, def: string): string => {
    const v = raw[key];
    return typeof v === "string" ? v.trim() : def;
  };

  const getStringList = (key: string, def: string[]): string[] => {
    const v = raw[key];
    if (Array.isArray(v)) return v.map(String).filter(Boolean);
    return def;
  };

  // #413: a connection-type entry serializes into `- {type}: target` lines,
  // so it must satisfy the same single-token rule as a target (non-empty, no
  // SLUG_WS_CHARS — CONNECTION_RE's type group is one non-whitespace run). A
  // whitespace-carrying entry passes the membership check but then writes a
  // line that never round-trips (dead edge) or splits on read (forged
  // entry) — the config-reachable version of the #398/#408 target holes.
  // Warn-and-drop, not hard-error: one junk entry must not brick the server,
  // and a dropped type is simply rejected at write time by the membership
  // check. Statuses are deliberately NOT token-validated: they live in YAML
  // frontmatter, which round-trips arbitrary strings — no structural failure
  // mode. Pinned against the CLI by schema/vocab-token-parity.json.
  const connectionTypes = getStringList("connection_types", [...DEFAULT_CONNECTION_TYPES])
    .filter((t) => {
      if (!isRoundTrippableTarget(t)) {
        console.error(
          `[schist] Ignoring connection_types entry ${JSON.stringify(t)}: ` +
          `not a single whitespace-free token — a connection line using it could never round-trip through the parser`
        );
        return false;
      }
      if (!isIndexableConnectionType(t)) {
        console.error(
          `[schist] Ignoring connection_types entry ${JSON.stringify(t)}: ` +
          `it does not start with an ASCII letter or digit, so the connection rule indexes no edge of this type`
        );
        return false;
      }
      return true;
    });

  return {
    name: getString("name", path.basename(vaultRoot)),
    path: vaultRoot,
    // Trailing slashes are stripped and an entry that was only slashes is
    // dropped, as the CLI's commands._directories does (#469): the two writers
    // must agree on which directories exist. Pinned by
    // schema/directories-entry-parity.json.
    directories: getStringList("directories", [...loadCanonicalDirectories()])
      .map((d) => d.replace(/\/+$/, ""))
      .filter(Boolean),
    connectionTypes,
    statuses: getStringList("statuses", [...DEFAULT_STATUSES]),
    writeBranch: getString("write_branch", "drafts"),
  };
}

// Fallback vocabularies for a schist.yaml that exists but omits the key.
// These MUST match cli/schist/default.yaml — the canonical default `schist
// init` writes and the CLI's own fallback — or the two write paths enforce
// different vocabularies on the same partial-config vault (#403: this list
// omitted "references", so MCP rejected an edge type `schist link` accepted).
// Exported for the parity test that pins them against the YAML file.
// KNOWN ASYMMETRY (#414): `directories` falls back via a RUNTIME read of that
// same default.yaml (loadCanonicalDirectories) while these two are baked at
// build time — a default.yaml patched in place skews vocab but not
// directories, and independently-versioned pip/npm installs can re-skew the
// baked copy with no repo test running. Both are tracked in #414 (doctor
// version-skew check + unify-or-document the fallback split); don't silently
// "fix" one side here without reading that issue first.
export const DEFAULT_CONNECTION_TYPES = [
  "extends", "contradicts", "supports", "replicates",
  "applies-method-of", "reinterprets", "related", "references",
] as const;
export const DEFAULT_STATUSES = ["draft", "review", "final", "archived"] as const;

export function triggerIngestion(vaultRoot: string): void {
  const dbPath = path.join(vaultRoot, ".schist", "schist.db");

  // Spawn the `schist-ingest` console script registered by the schist
  // CLI package (cli/pyproject.toml). Works for both `pip install schist`
  // and `pip install -e ./cli` setups; ENOENTs cleanly if the CLI was
  // never installed (in which case the post-commit hook also can't run).
  // Honours SCHIST_INGEST_BIN env (#123) for operators pinning a version.
  const child = spawn(schistCliBin("schist-ingest"), ["--vault", vaultRoot, "--db", dbPath], {
    cwd: vaultRoot,
    stdio: "ignore",
  });
  child.unref();
  child.on("error", (err) => {
    console.error("[schist] ingestion failed:", err);
  });
}

const SYNC_ERROR_SENTINEL = ".schist/last-sync-error";
const SYNC_RETRY_TIMEOUT_MS = 30_000;
const SYNC_STATUS_TIMEOUT_MS = 10_000;

/**
 * Write a sync-failure sentinel so agents have a visible trace when a
 * background push silently fails. `readSyncWarning` surfaces it on reads and
 * blocks subsequent write tools until successful sync recovery clears it.
 */
async function writeSyncError(vaultRoot: string, message: string): Promise<void> {
  try {
    const sentinelPath = path.join(vaultRoot, SYNC_ERROR_SENTINEL);
    await fs.mkdir(path.dirname(sentinelPath), { recursive: true });
    const entry = `${new Date().toISOString()} ${message}\n`;
    // Atomic write (#124): tmp + rename so concurrent readers never observe
    // a zero-byte truncate-in-progress state. Uniquified by pid+timestamp
    // so two concurrent writers don't clobber each other's tmp file (only
    // the rename target races, and POSIX rename is atomic). After the
    // rename both writers' content is consistent — last write wins, which
    // matches the pre-#124 fs.writeFile semantics; the gain is just
    // crash-safety for readers.
    const tmpPath = `${sentinelPath}.tmp-${process.pid}-${Date.now()}`;
    await fs.writeFile(tmpPath, entry);
    await fs.rename(tmpPath, sentinelPath);
  } catch {
    // Can't write the sentinel either — truly nothing we can do.
  }
}

/**
 * Sanitize sentinel content before embedding it in an agent-facing warning.
 * Strips non-printable / control characters (which could include ANSI
 * escapes or fake newlines an attacker with vault write might use to steer
 * an agent's instruction-following), and caps length at 500 chars to bound
 * response size. The sentinel is normally written by writeSyncError with
 * a small ISO timestamp + message, so legitimate content is unaffected.
 */
function sanitizeSentinelContent(raw: string): string {
  const cleaned = raw.replace(/[^\x20-\x7e\t\n]/g, "?").trim();
  return cleaned.length > 500 ? cleaned.slice(0, 500) + "…" : cleaned;
}

function parseSyncErrorText(sanitized: string): { timestamp?: string; contents: string } {
  const match = sanitized.match(/^(\S+)\s+([\s\S]*)$/);
  const timestamp = match?.[1]?.match(/^\d{4}-\d{2}-\d{2}T/) ? match[1] : undefined;
  return { timestamp, contents: timestamp ? (match?.[2] ?? "") : sanitized };
}

function formatSyncErrorAge(timestamp?: string): string | undefined {
  if (!timestamp) return undefined;
  const then = Date.parse(timestamp);
  if (!Number.isFinite(then)) return undefined;
  const ageMs = Date.now() - then;
  if (ageMs < 0) return "less than 1 minute ago";
  const minutes = Math.floor(ageMs / 60_000);
  if (minutes < 1) return "less than 1 minute ago";
  if (minutes < 60) return `${minutes} minute${minutes === 1 ? "" : "s"} ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 48) return `${hours} hour${hours === 1 ? "" : "s"} ago`;
  const days = Math.floor(hours / 24);
  return `${days} day${days === 1 ? "" : "s"} ago`;
}

async function readSyncWarning(vaultRoot: string): Promise<string | undefined> {
  const sentinelPath = path.join(vaultRoot, SYNC_ERROR_SENTINEL);
  let rawText: string;
  try {
    rawText = await fs.readFile(sentinelPath, "utf-8");
  } catch (e: unknown) {
    // ENOENT is the healthy case — no sentinel means no recent failure.
    // Any other error (EACCES on permission flip, EISDIR if something
    // mkdir'd over the sentinel path) is itself a sync-detection problem
    // worth surfacing. Without the distinction we'd silently report
    // "healthy" while sync detection is actually broken.
    const code = (e as NodeJS.ErrnoException).code;
    if (code === "ENOENT") return undefined;
    return `Sync-failure sentinel exists but is unreadable (${code ?? "unknown error"}). Sync state may be diverging silently.`;
  }
  const errText = sanitizeSentinelContent(rawText);
  if (!errText) return undefined;
  const parsed = parseSyncErrorText(errText);
  const age = formatSyncErrorAge(parsed.timestamp);
  const ageClause = age ? ` Sync failed ${age}.` : "";
  // Descriptive phrasing (not imperative). A dirty sentinel is cleared only
  // by successful sync recovery, not by context reads.
  return `Recent background sync failure:${ageClause} ${parsed.contents}. Writes may not have reached the hub. \`sync_status\` reports divergence and \`sync_retry\` can retry and clear this state.`;
}

/**
 * Failure classes that mean "we never got an answer from the hub", as opposed
 * to "the hub refused our content" (#531).
 *
 * The distinction decides whether writing again makes things worse. An
 * unreachable hub is just being offline: commits land locally, in order, and
 * push when the network returns — and #500 rebases whatever divergence
 * accumulated meanwhile. A refusal is a decision about the content that will
 * not change by itself, and every subsequent write rides on the same
 * all-or-nothing push.
 *
 * `rate-limited` is deliberately NOT here even though it clears with time:
 * the hub DID answer, and `notes_per_sync` is a per-push limit, so letting
 * notes pile up can turn "wait an hour" into a batch too big to push at all.
 */
const SELF_CLEARING_FAILURE_CLASSES: ReadonlySet<PushFailureClass> = new Set([
  "transport",
  "timeout",
]);

const DEFAULT_SYNC_OFFLINE_GRACE_MS = 24 * 60 * 60 * 1000;

/**
 * How long an unreachable hub stays a warning before it becomes a block.
 *
 * A guess, on purpose: the MCP server deliberately does not parse the hub's
 * `rate_limits` (hub-only, to avoid parser skew — see #511), so it cannot
 * know how large an accumulated batch is too large to push. Conservative and
 * overridable beats clever and wrong. Read per call so tests and operators
 * can change it without a restart.
 */
function syncOfflineGraceMs(): number {
  const raw = process.env.SCHIST_SYNC_OFFLINE_GRACE_MS;
  if (raw === undefined || raw.trim() === "") return DEFAULT_SYNC_OFFLINE_GRACE_MS;
  const parsed = Number(raw);
  // Note `>= 0`, not a truthiness check: 0 is a meaningful setting ("never
  // allow writes on a stale sentinel"), and `||` would silently discard it.
  return Number.isFinite(parsed) && parsed >= 0 ? parsed : DEFAULT_SYNC_OFFLINE_GRACE_MS;
}

/** Age of the sentinel, preferring its own timestamp over the file mtime. */
function sentinelAgeMs(
  state: { timestamp?: string; mtimeMs: number },
  now: number,
): number | null {
  if (state.timestamp !== undefined) {
    const parsed = Date.parse(state.timestamp);
    if (!Number.isNaN(parsed)) return Math.max(0, now - parsed);
  }
  if (Number.isFinite(state.mtimeMs)) return Math.max(0, now - state.mtimeMs);
  return null;
}

/** Per-class remedy, so the message names the actual way out. */
function syncDirtyRemedy(cls: PushFailureClass | null, ageClause: string): string {
  switch (cls) {
    case "acl-rejected":
      return "The hub refused this content, and retrying pushes the same rejection. The " +
        "REJECTED: lines say why: a path out of scope for your identity (move the note under " +
        "a directory it may write; see vault.yaml), a note that does not open with a plain `---` line, " +
        "or a path that is not valid UTF-8 (fix the file). Then run `sync_retry`.";
    case "rate-limited":
      return "The hub rate-limited the push. It will accept a retry once the window resets; " +
        "writes stay blocked until then so the pending batch doesn't outgrow the hub's " +
        "notes_per_sync limit. Run `sync_retry` after the retry-after window in `sync_status`.";
    case "non-fast-forward":
      return "The spoke diverged from the hub and automatic recovery could not rebase it " +
        "(dirty working tree, or a rebase conflict). Run `sync_retry mode=pull-rebase-push` " +
        "after committing or stashing local changes.";
    case "transport":
    case "timeout":
      return `The hub has been unreachable${ageClause}. Writes were allowed while it looked ` +
        "like a transient outage; blocking now to stop unbounded local-only accumulation. " +
        "Check connectivity to the hub, then run `sync_retry`.";
    // #636: this is a PERMANENT block, unlike every case above — `sync_retry`
    // spawns the same missing binary and fails with the same ENOENT, so the
    // generic default's "run sync_retry" (below) sends an agent toward an
    // action that cannot work and loops it with no exit path. The correct
    // remedy already exists, in prose, inside the sentinel itself
    // (spawnPathHint) — this case exists so the write-BLOCK message doesn't
    // contradict it with worse advice appended right after.
    case "spawn-failed":
      return "The schist CLI binary was not found by this server process — running " +
        "`sync_retry` will fail with the same error. Set `SCHIST_BIN` to the binary's " +
        "absolute path in this MCP client's environment and restart the client; " +
        "`schist doctor` reports which clients are affected.";
    // #642: this sentinel only exists once `triggerSpokePush`'s own
    // `hasStaleGitOperation`-gated `--force` retry already ran and failed
    // (recoverDivergedSpoke, tools.ts:1190), so the git operation is still
    // live — `sync_retry` passes force=false on every caller-driven path
    // (only that internal auto-retry ever passes true), and re-running it
    // against a still-stuck repo fails identically. The fix has to happen
    // in the vault, not through this MCP server.
    case "stale-git-state":
      return "A git operation was left in progress in the vault (a stuck rebase, merge, " +
        "or a stale `index.lock`) — `sync_retry` cannot resolve this by itself and will " +
        "fail the same way again. Resolve the git state manually first (`git rebase " +
        "--abort` or `git merge --abort` in the vault, or remove `index.lock` from the " +
        "vault's git directory (`git rev-parse --absolute-git-dir` prints it; it is " +
        "not `.git/` for a gitfile-format vault) after confirming no git process is " +
        "running), then run `sync_retry mode=pull-rebase-push`.";
    default:
      return "Run `sync_retry` after checking `sync_status`; writes resume after a successful " +
        "push clears the sync error. If recovery keeps failing, remove " +
        "`.schist/last-sync-error` manually only as a last resort.";
  }
}

async function blockWriteIfSyncDirty(vaultRoot: string): Promise<ToolError | null> {
  // Only spokes can diverge from a hub, and only spokes have a recovery path:
  // both `sync_retry` and `triggerSpokePush` are spoke-gated. Blocking a
  // non-spoke (e.g. a demoted vault or env-drift to a folder carrying a stale
  // sentinel) would refuse writes with no way to clear them — a permanent
  // deadlock. A standalone vault has no hub, so the divergence rationale
  // doesn't apply; never block it.
  if (!(await isSpokeVault(vaultRoot))) return null;
  const syncWarning = await readSyncWarning(vaultRoot);
  if (syncWarning === undefined) return null;

  // #531: a write is the ONLY in-band trigger for a background push, so
  // blocking writes also removes the mechanism that would clear the sentinel
  // — the same no-recovery deadlock this function already refuses to create
  // for non-spokes. For an unreachable hub that deadlock is pure cost: the
  // failure fixes itself, and letting the write through re-tests it.
  //
  // Fail closed everywhere else. An unknown class, an unparseable or
  // unreadable sentinel, or a pre-#501 sentinel with no [class] marker all
  // block: this gate is where a classifier bug would turn into real
  // divergence, so it is never the optimistic party.
  const state = await readSyncErrorState(vaultRoot);
  const cls = state?.failure_class ?? null;
  let ageClause = "";
  if (state !== null && cls !== null && SELF_CLEARING_FAILURE_CLASSES.has(cls)) {
    const age = sentinelAgeMs(state, Date.now());
    if (age !== null && age < syncOfflineGraceMs()) {
      // Allowed, not silent: every gated write tool attaches `syncWarning` to
      // its response, so the agent is still told the note has not reached the
      // hub. The trade is "refuse" for "inform", which only holds if the
      // telling actually happens.
      return null;
    }
    if (age !== null) ageClause = ` for ${Math.floor(age / (60 * 60 * 1000))}h`;
  }

  return {
    error: "SYNC_DIRTY",
    message:
      `${syncWarning} Refusing this write to avoid compounding spoke/hub divergence. ` +
      syncDirtyRemedy(cls, ageClause),
  };
}

async function readSyncErrorState(vaultRoot: string): Promise<SyncStatusResponse["last_sync_error"] & { mtimeMs: number } | null> {
  const sentinelPath = path.join(vaultRoot, SYNC_ERROR_SENTINEL);
  let stat;
  try {
    stat = await fs.stat(sentinelPath);
  } catch {
    return null;
  }

  try {
    const rawText = await fs.readFile(sentinelPath, "utf-8");
    const sanitized = sanitizeSentinelContent(rawText);
    if (!sanitized) return null;
    const { timestamp, contents } = parseSyncErrorText(sanitized);
    return { timestamp, contents, failure_class: parseFailureClass(contents), mtimeMs: stat.mtimeMs };
  } catch (e: unknown) {
    const code = (e as NodeJS.ErrnoException).code;
    return {
      contents: `Sync-failure sentinel exists but is unreadable (${code ?? "unknown error"})`,
      mtimeMs: stat.mtimeMs,
    };
  }
}

async function clearSyncErrorIfUnchanged(vaultRoot: string, originalMtimeMs: number | null): Promise<boolean> {
  if (originalMtimeMs === null) return false;
  const sentinelPath = path.join(vaultRoot, SYNC_ERROR_SENTINEL);
  try {
    const stat = await fs.stat(sentinelPath);
    if (stat.mtimeMs !== originalMtimeMs) return false;
    await fs.rm(sentinelPath, { recursive: true, force: true });
    return true;
  } catch {
    return false;
  }
}

/**
 * Validates and normalizes a `limit` argument from a cursor-adopting tool
 * (#108). Accepts a value the JSON-schema layer already rejected (defense
 * in depth — the registry now declares `{ type: "integer", minimum: 1 }`
 * so well-behaved clients never reach this fallback). Handles:
 *
 *   - non-numeric (string from sloppy client, boolean, null, etc) → default
 *   - NaN / ±Infinity → default
 *   - fractional → truncate via Math.trunc, then clamp
 *   - zero / negative → default (matches canonicalize's `limit: 0` collapse)
 *   - >cap → clamp to cap
 *
 * Pre-#108 the handlers only checked `requested <= 0`, which left
 * stringified numbers (`"50" <= 0 === false`) flowing into Math.min and
 * triggering implicit string concat downstream — corrupting offset math
 * and cursor offsets. See #108 for the full failure mode.
 */
function validateLimit(requested: unknown, defaultVal: number, cap: number): number {
  if (typeof requested !== "number" || !Number.isFinite(requested)) return defaultVal;
  const n = Math.trunc(requested);
  if (n <= 0) return defaultVal;
  return Math.min(n, cap);
}

/**
 * Resolves which schist CLI binary to spawn. Parameterized so operators can
 * pin EACH of the two CLI binaries (`schist` for sync, `schist-ingest` for
 * post-commit indexing) independently — useful on hosts that have multiple
 * installs via `uv tool install` / `pipx`. (#123)
 *
 * Defaults to the binary name on PATH (what every install method produces).
 *
 * Why not `python3 -m schist`: under `uv tool install` and `pipx`, the
 * CLI ships in an isolated venv so the console-script is on PATH but the
 * `schist` module is NOT importable from the default `python3`. `python3
 * -m schist` then fails with ModuleNotFoundError and the failure surfaces
 * silently via the .schist/last-sync-error sentinel — see #120 for the
 * specific incident that motivated using the console-scripts here.
 *
 * **Version-coherence warning:** if an operator pins one binary via env
 * but not the other, sync and ingest may run different schist versions —
 * commits go through one version's schema while SQLite gets rebuilt by
 * another. CHANGELOG documents the coherence requirement; we don't
 * enforce it here because the parallel-version testing case is legitimate.
 *
 * `?.trim() || ...` (not `??`) so an exported-but-empty env var (e.g.
 * `SCHIST_BIN=""`) falls back to the default rather than spawning "" and
 * ENOENT.
 */
function schistCliBin(binName: "schist" | "schist-ingest"): string {
  const envVar = binName === "schist-ingest" ? "SCHIST_INGEST_BIN" : "SCHIST_BIN";
  return process.env[envVar]?.trim() || binName;
}

/**
 * Tracks vaults with an in-flight `schist sync push` child so concurrent
 * write tools coalesce instead of spawning N competing pushes (#122). A
 * write-heavy session (e.g. distillation runs that produce 20+ rapid
 * `create_note` calls) used to spawn 20 detached pushes — first grabs
 * `.git/index.lock`, rest fail with lock contention, each writes a fresh
 * sentinel and the agent sees an oscillating warning loop.
 *
 * The in-flight push will naturally batch any commits that landed while
 * it was running (`git push` sends current `HEAD`), so coalescing here
 * doesn't lose data. After the push exits, the next write tool's call to
 * `triggerSpokePush` spawns a fresh push for whatever's still ahead of
 * the hub. This trades the "every write triggers its own push" property
 * for "no spawn storms"; the timing slip is bounded by a single push's
 * runtime.
 */
type SyncCommandOutcome = {
  ok: boolean;
  code?: number | null;
  signal?: NodeJS.Signals | null;
  error?: string;
  stdout?: string;
  stderr?: string;
  timedOut?: boolean;
};

function truncateOutput(s: string, cap = 12_000): string {
  if (s.length <= cap) return s;
  // Keep both ends. A head-only cap discarded git's last line — the one
  // that says what to do — whenever the hub listed enough violating files
  // to blow the cap, and tailOutput downstream then "tailed" the middle.
  const half = Math.floor(cap / 2);
  return s.slice(0, half) + "\n...[truncated]...\n" + s.slice(-half);
}

async function runCommand(
  command: string,
  args: string[],
  opts: {
    cwd: string;
    timeoutMs: number;
    env?: NodeJS.ProcessEnv;
    capture?: boolean;
    stdin?: string;
    /**
     * For output parsed as data, not shown (#705): stdout is returned whole
     * (no truncation, which fused half-paths and desynced NUL records) as a
     * latin1 string holding the exact bytes, one byte per character, and
     * stdin is written back the same way. A path that is not UTF-8 then
     * round-trips to the next git command unchanged; decode for display with
     * displayPath().
     */
    binary?: boolean;
  }
): Promise<SyncCommandOutcome> {
  return await new Promise<SyncCommandOutcome>((resolve) => {
    const child = spawn(command, args, {
      cwd: opts.cwd,
      env: opts.env ?? process.env,
      detached: true,
      stdio: [
        opts.stdin !== undefined ? "pipe" : "ignore",
        ...(opts.capture ? (["pipe", "pipe"] as const) : (["ignore", "ignore"] as const)),
      ],
    });
    if (opts.stdin !== undefined) {
      // EPIPE if the child exits before consuming stdin (e.g. usage error) —
      // swallow it; the exit-code path already reports the failure.
      child.stdin?.on("error", () => { /* ignored */ });
      child.stdin?.end(opts.binary ? Buffer.from(opts.stdin, "latin1") : opts.stdin);
    }
    let stdout = "";
    const stdoutChunks: Buffer[] = [];
    let stderr = "";
    let settled = false;

    const finish = (outcome: SyncCommandOutcome): void => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve({
        ...outcome,
        stdout: !opts.capture ? undefined
          : opts.binary ? Buffer.concat(stdoutChunks).toString("latin1")
          : truncateOutput(stdout),
        stderr: opts.capture ? truncateOutput(stderr) : undefined,
      });
    };

    child.stdout?.on("data", (chunk: Buffer) => {
      if (opts.binary) stdoutChunks.push(chunk);
      else stdout += chunk.toString("utf-8");
    });
    child.stderr?.on("data", (chunk: Buffer) => { stderr += chunk.toString("utf-8"); });

    const killGroup = (sig: NodeJS.Signals): void => {
      if (child.pid === undefined) return;
      try { process.kill(-child.pid, sig); } catch { /* already dead */ }
    };
    const timer = setTimeout(() => {
      killGroup("SIGTERM");
      setTimeout(() => killGroup("SIGKILL"), 500);
      finish({ ok: false, timedOut: true, error: `timed out after ${opts.timeoutMs}ms` });
    }, opts.timeoutMs);

    child.on("error", (err) => {
      finish({ ok: false, error: err.message });
    });
    child.on("exit", (code, signal) => {
      finish({ ok: code === 0, code, signal });
    });
    child.on("close", (code, signal) => {
      finish({ ok: code === 0, code, signal });
    });
  });
}

type SchistSyncOptions = {
  force?: boolean;
  autostash?: boolean;
  /** push: send existing commits only (the background push, #724). */
  noCommit?: boolean;
};

async function runSchistSync(
  vaultRoot: string,
  action: "pull" | "push",
  timeoutMs = SYNC_RETRY_TIMEOUT_MS,
  { force = false, autostash = false, noCommit = false }: SchistSyncOptions = {},
): Promise<SyncCommandOutcome> {
  const args = ["--vault", vaultRoot, "sync", action];
  if (force) args.push("--force");
  // Opt-in, for the explicit sync_retry pull only. Implicit pulls (the
  // pre-read pull, triggerSpokePush's recovery) must never stash a user's
  // uncommitted edits behind their back.
  if (autostash && action === "pull") args.push("--autostash");
  // The background push only (#724): this server commits every write itself,
  // so the push it spawns must not stage or commit. When it did, its index
  // lock collided with the next write's commit (#719) and its commit swept
  // that write's staged note in under `sync(<id>)`. Explicit sync_retry
  // pushes still commit stray files.
  if (noCommit && action === "push") args.push("--no-commit");
  return runCommand(schistCliBin("schist"), args, { cwd: vaultRoot, timeoutMs, env: process.env, capture: true });
}

/** The command outcome and the diagnosis eventually committed to the sentinel.
 *
 * Recovery can stop after the initial push has failed (for example because a
 * rebase is already in progress).  Keeping only that initial outcome made an
 * awaiter report a non-fast-forward while sync_status correctly reported the
 * later stale-git-state diagnosis (#542).
 */
type InFlightSpokePushResult = {
  outcome: SyncCommandOutcome;
  failure: string | null;
};

const inFlightSpokePushes = new Map<string, Promise<InFlightSpokePushResult>>();

async function hasStaleGitOperation(vaultRoot: string): Promise<boolean> {
  let gitDir = path.join(vaultRoot, ".git");
  try {
    if ((await fs.stat(gitDir)).isFile()) {
      // In a linked worktree or --separate-git-dir vault, .git points to the
      // real operation state. Let Git resolve it instead of parsing the file.
      const resolved = await runCommand("git", ["rev-parse", "--absolute-git-dir"],
        { cwd: vaultRoot, timeoutMs: 5_000, capture: true });
      if (!resolved.ok || !resolved.stdout?.trim()) return true;
      gitDir = resolved.stdout.trim();
    }
  } catch {
    return false;
  }
  const sentinels = [
    path.join(gitDir, "rebase-merge"),
    path.join(gitDir, "rebase-apply"),
    path.join(gitDir, "MERGE_HEAD"),
    path.join(gitDir, "index.lock"),
  ];
  for (const sentinel of sentinels) {
    try {
      await fs.access(sentinel);
      return true;
    } catch {
      // absent is healthy for this sentinel
    }
  }
  return false;
}

// Single-sourced in BEHAVIOUR with cli/schist/sync.py's
// `_NETWORK_ERROR_MARKERS` via schema/transport-classification-parity.json,
// which both this file's tests and cli/tests/test_sync.py run. The two lists
// were hand-maintained and drifted in both directions: seven phrasings the
// CLI knew were missing here (#604 — "recv failure", "send failure" and
// "empty reply from server" among them, so a curl mid-transfer drop was
// sentinel-classified "other"), four here were missing from the CLI
// (#605/#606), and `unable to access` outlived its removal from the CLI.
//
// `unable to access` is GONE (#594). It is git's generic HTTP wrapper,
// stamped on 401/403/404 as readily as on a dead socket, so it classified an
// auth refusal as retriable transport — and under #531, which would treat
// transport as self-clearing, that would OPEN the write gate for a refusal
// no wait can fix. Nothing is lost: git always pairs the wrapper with the
// underlying curl reason, and those reasons are enumerated here.
export const TRANSPORT_PATTERNS = [
  "could not resolve",                     // ssh "hostname" and curl "host"
  "temporary failure in name resolution",
  "failed to connect",
  "couldn't connect",
  "connection refused",
  "connection reset",
  "connection closed",
  "connection timed out",
  "operation timed out",
  "recv failure",
  "send failure",
  "empty reply from server",
  "network is unreachable",
  "no route to host",
  "broken pipe",
  "the remote end hung up",
  "early eof",
  "kex_exchange_identification",
];

// WHERE those match is half the rule. Every entry above is ordinary enough to
// be a FILENAME, and filenames reach this classifier: `classifyPushFailure`
// runs against combined stdout+stderr, the hub echoes offending paths into
// its rejections, and two purely LOCAL failures echo vault paths verbatim
// (the ignore guard's blocking list and the pre-commit secret scanner). A
// dirty worktree blocked by `notes/recv failure.md` would otherwise be
// classified `transport` — steerable by anyone with vault write, and in the
// direction that #531 would turn into an opened gate. Restricting the match
// to lines a transport PRODUCER wrote is the same rule the CLI applies, and
// it is why ordinary phrasings can be listed above at all.
//
// `error:` is deliberately not a producer prefix: git writes it for local
// faults, and a ref name it quotes would steer exactly like a filename.
//
// The optional `Detail:` lead is sync.py's OWN wrapper (sync.py:1099/1104),
// `print(f"  Detail: {output}", file=sys.stderr)` — not a passthrough of
// adversary content. It mangles only OUTPUT's first line, so the classifier
// that reads a captured `schist sync push`/pull stderr (this file, via
// `.schist/last-sync-error` and live subprocess capture) saw e.g.
// "  Detail: ssh: connect to host … Connection refused" fail the anchor
// while the same text un-wrapped passed — a real push (offline hub) fell
// through to `other`, which #531's write-gate fails closed on, silently
// keeping the exact deadlock the gate exists to clear. Tolerating this one
// literal prefix doesn't reopen the filename-steering risk above: the
// producer TOKEN (ssh/curl/fatal/…) must still follow it immediately, so a
// vault path would need to be literally named "Detail: ssh …" to forge it —
// no narrower than the pre-existing `remote` prefix risk (#617).
const TRANSPORT_PRODUCER_LINE_RE =
  /^(?:\s*Detail:\s*)?(?:ssh|curl|fatal|remote|packet_write_wait|kex_exchange_identification|connection closed by remote host)\b[^\n]*/gim;

// ssh's two phrasings: "connect to host X port N" at connect time, and
// "Connection to X port N" when an established connection drops mid-transfer
// (packet_write_wait). The CLI missed the second until #601.
const TRANSPORT_CONNECT_SHAPE_RE = /conn(?:ect to host|ection to) \S+ port \d+/i;

/** Transport evidence, counted only on producer-owned lines. */
/**
 * The single producer-owned line that carries transport evidence, if any —
 * same role RETRY_WINDOW_RE plays for rate-limited (#539): the specific text
 * a later re-read needs to see, not just the boolean verdict. Case of the
 * returned line is preserved (callers needing a lowercase check do it
 * themselves) so `tailOutput` (#634) can re-embed it in the sentinel without
 * mangling casing a human reads.
 */
function transportEvidenceLine(text: string): string | undefined {
  const producerLines = text.match(TRANSPORT_PRODUCER_LINE_RE);
  if (!producerLines) return undefined;
  return producerLines.find((line) => {
    const lower = line.toLowerCase();
    return (
      TRANSPORT_PATTERNS.some((pattern) => lower.includes(pattern)) ||
      TRANSPORT_CONNECT_SHAPE_RE.test(lower)
    );
  });
}

function isTransportFailure(text: string): boolean {
  return transportEvidenceLine(text) !== undefined;
}

// Match the hub's own error line. Local diagnostics and commit subjects can
// also contain these phrases. Only a transient error gets a grace period.
// The hub also says ERROR (not REJECTED) when it could not read its own
// vault.yaml or the branch it serves (a git timeout or failure there): the
// push may land on a retry, and the fix is on the hub, not in the push.
const HUB_TRANSIENT_RE = /^remote:\s*error: (?:timed out diffing|the hub could not read)\b/m;

// The hub REFUSING our content. pre_receive.py prefixes every such line
// "REJECTED:" — out-of-scope writes, unknown identity, cannot determine
// identity, the pinning message, and `failed to load vault.yaml`, whose own
// text carries no hub-specific phrase. One anchored prefix replaces the
// per-message list AND the old `identity` + `rejected` conjunction, which was
// two loose substrings over the whole combined output: the worst shape in this
// file and the one memory #237 is about.
const HUB_REFUSAL_RE = /^remote:\s*rejected:/m;

// #511's forced command refuses BEFORE receive-pack starts — wrong repo, wrong
// verb, interactive shell, unparseable authorized_keys entry — so there is no
// pre-receive, no hook, and no "declined" wrapper to catch it. The spoke sees
// only this line plus "fatal: Could not read from remote repository.", which
// matches no transport pattern, so the clearest possible refusal fell through
// to "other"/retriable and an agent confined to another repo retried forever.
// schist-shell writes before exec, so the line is unprefixed at line start —
// anchored, because a vault path is arbitrary and colons are legal in
// filenames, so an unanchored form let a junk-file warning naming
// "research/schist-shell: x.md~" turn an unreachable hub into a permanent
// refusal. That is #535 again, sourced from the vault instead of the hostname.
// `failed to exec git shell` is deliberately excluded: an execvp OSError is a
// hub-side operational fault (missing binary, EAGAIN under fork pressure), not
// an authorization decision (hub_shell.py:182).
const SHELL_REFUSAL_RE =
  /^schist-shell: (?!failed to exec )/m;

// The hub's rate-limit refusal, anchored on the literal line rate_limit.py's
// _format_rejection builds: "REJECTED: rate limit exceeded (<limit>: n/m)".
// Requiring the limit's NAME is what keeps arbitrary text — vault note paths,
// commit subjects, the fail-open warning — from claiming to be a rate limit.
const RATE_LIMIT_REJECTION_RE = /^remote:\s*rejected: rate limit exceeded \((notes_per_sync|git_syncs_per_hour)\b/mi;

// The retry window, anchored on _format_rejection's own line
// (rate_limit.py:216-221). Unanchored, this was the same steerable-substring
// defect one axis over: the class was anchored but RETRIABILITY was decided by
// a bare "retry after", and the junk-skip warning relays arbitrary vault paths
// into the SAME stderr as a real hub rejection and then keeps syncing
// (sync.py:674-677, unlike the blocking path which exits). A note under
// "notes/retry after review/" therefore made a stateless notes_per_sync
// rejection look windowed and put an agent back in the retry loop this was
// added to prevent.
const RETRY_WINDOW_RE = /^remote:\s*retry after: \d+ seconds\b/mi;

// The hub's content refusal (format_rejection in pre_receive.py), the only
// block in which it echoes pusher-chosen text: the identity, each refused path
// and the directory printed as its scope. A hub before #813 printed the scope
// unescaped, so a newline in a directory name put a forged "REJECTED: rate
// limit exceeded" or "ERROR: timed out diffing" line into the refusal. The
// first made a permanent refusal look retriable; the second read as transport,
// which is self-clearing, so writes stayed open while every push was refused.
// Neither hub reason can follow this header: the rate limit runs only after
// the ACL passes, and a diff timeout returns before the header is printed
// (ref reasons and the diff-timeout line come first, and are kept). So the
// three hub-reason patterns read only the text before it. A forged header can
// only cut evidence off, which turns a retriable rate limit into a refusal:
// the push stops retrying rather than retrying forever.
const CONTENT_REFUSAL_HEADER_RE = /^remote:\s*rejected: push contains\b/mi;

// A stored sentinel puts the first line of output on the same line as its
// "<prefix> [<class>]: " marker, so a refusal header there is not at line
// start. Matched only at the start of the whole text (no `m` flag), where the
// marker is, and only with a real class name in the brackets, so neither a
// "]: " later in the output nor a first-line local warning that quotes a path
// moves the cut.
const SENTINEL_CONTENT_REFUSAL_RE =
  /^[^\n]*? \[(?:non-fast-forward|acl-rejected|rate-limited|transport|stale-git-state|timeout|spawn-failed|other)\]:\s+(?=remote:\s*rejected: push contains\b)/i;

/** The part of `text` before the hub's content refusal, where only the hub writes. */
function hubReasonText(text: string): string {
  if (SENTINEL_CONTENT_REFUSAL_RE.test(text)) return "";
  const header = CONTENT_REFUSAL_HEADER_RE.exec(text);
  return header ? text.slice(0, header.index) : text;
}

const STALE_STATE_PATTERNS = [
  "index.lock",
  "another git process seems to be running",
  "rebase in progress",
  "you have unmerged paths",
];

// #596: `format_rejection` (pre_receive.py) echoes the offending FILEPATH
// verbatim into the hub's own ACL refusal, and git relays every line of that
// prefixed `remote: `. A note named `notes/updates were rejected.md` (or
// `notes/(fetch first).md` / `notes/(non-fast-forward).md`) then puts git's
// own non-fast-forward wording inside a genuine ACL refusal — reproduced
// against a real `git push`/pre-receive. Worse than a wrong header: this
// class gates #500's auto-recovery (`classifyPushFailure(outcome) ===
// "non-fast-forward"`), so a crafted filename aims a pull-rebase-push loop
// at a refusal that can never succeed, and the ACL rejection is never
// reported as one — the "steerable substring that OPENS a gate" shape of
// #535/#584. Mirrors `_NON_FAST_FORWARD_RE` in cli/schist/sync.py: `! `
// and `hint:` at line start are git's own local wrapper output, never
// something the hub's echoed text or a vault filename can forge. The two
// parenthetical tokens are dropped as free-floating alternatives — they
// only ever appear ON the `! [rejected]` line, which is already matched.
const NON_FAST_FORWARD_RE = /^\s*!\s*\[rejected\]|^\s*hint:.*updates were rejected/m;
// sync.py writes this as the FIRST stderr line only after its own Git
// classifier has decided the push diverged. Other CLI failure branches have
// different first lines, so hub output or a vault filename cannot forge it.
const CLI_DIVERGENCE_HEADER = "push rejected — the hub has commits this clone does not.";

/**
 * Classify a failed push from its captured output.
 *
 * Order matters. The hub's rate-limit and ACL rejections BOTH arrive wrapped
 * in git's generic "pre-receive hook declined" line, so the specific hub
 * reasons are tested before the generic ACL matcher — otherwise every
 * rate-limited push would be reported as an ACL violation and marked
 * non-retriable when it is in fact retriable after a wait.
 */
export function classifyPushFailure(outcome: SyncCommandOutcome): PushFailureClass {
  if (outcome.timedOut) return "timeout";
  if (outcome.error && outcome.code === undefined && outcome.signal === undefined) {
    return "spawn-failed";
  }
  const text = outcomeMessage(outcome).toLowerCase();
  // A hub-side transient is NOT a refusal about our content. pre_receive.py
  // distinguishes its own two prefixes deliberately — `REJECTED:` means "your
  // push", `ERROR:` means "the hub"; the diff-timeout path even says "the hub
  // may be under load; please retry the push" (pre_receive.py:457-464). Both
  // return 1, so git wraps both in "(pre-receive hook declined)" — which
  // means the generic wrapper alone would call the hub asking us to retry an
  // ACL violation and mark it non-retriable. Tested before isAclRejection.
  const hubReasons = hubReasonText(text);
  if (HUB_TRANSIENT_RE.test(hubReasons)) return "transport";
  if (/^remote:[ \t]+error: failed to diff\b/m.test(hubReasons)) return "other";
  // Anchored on the hub's own rejection line (rate_limit.py:211), NOT a bare
  // "rate limit" substring. This text is matched against combined stdout and
  // stderr, and two purely LOCAL failures echo vault paths into it verbatim —
  // the ignore guard's blocking list (sync.py:672) and the pre-commit secret
  // scanner's matches (sync.py:709). A note named "rate limit notes.md" then
  // classified as rate-limited, which since retriable derives from the class
  // also decides retriability and prints hub rate-limit remedies for what is
  // really a .gitignore problem. Anyone with vault write could steer it.
  // The bare substring also swallowed the hub's fail-OPEN warning
  // ("WARNING: RATE_LIMIT_BYPASSED — rate limit DB unavailable", allowing the
  // push), so an unrelated later failure read as rate-limited.
  if (RATE_LIMIT_REJECTION_RE.test(hubReasons)) return "rate-limited";
  // Non-fast-forward before ACL: the CLI's own header is first in stderr only
  // after its classifier selected divergence. Git's `! [rejected]` and hint
  // lines remain as fallback for raw Git output. Both are anchored so a hub
  // refusal echoing a filename cannot steal the divergence verdict (#596).
  if (text === CLI_DIVERGENCE_HEADER ||
      text.startsWith(CLI_DIVERGENCE_HEADER + "\n") ||
      NON_FAST_FORWARD_RE.test(text)) {
    return "non-fast-forward";
  }
  if (isAclRejection(outcome)) return "acl-rejected";
  if (isTransportFailure(text)) return "transport";
  if (STALE_STATE_PATTERNS.some((pattern) => text.includes(pattern))) return "stale-git-state";
  return "other";
}

/**
 * Keep the TAIL of command output: git prints the actionable line last.
 *
 * Two exceptions, both cases where the deciding evidence prints BEFORE
 * git's own trailing wrapper rather than after it, so a blind tail is
 * exactly what drops it:
 *
 * - The hub's named rate-limit line (#540) — git_syncs_per_hour is a windowed
 *   limit even if an older hub omits or rewords `Retry after:`. A later read
 *   of the truncated sentinel needs that name to reproduce retriability.
 *   Preserve the retry line too for older sentinels that lack the limit name.
 * - The transport producer line `classifyPushFailure` matched to reach the
 *   `transport` class in the first place (#634) — without it, a long
 *   connect-time failure (`ssh: connect to host … Connection refused`,
 *   git's wrapper trailing after) can write a sentinel whose bracket says
 *   `[transport]` while its own displayed detail carries none of the
 *   evidence for it.
 *
 * Each is kept to exactly ONE line — RETRY_WINDOW_RE structurally can
 * only ever match once (the hub prints it once), and `transportEvidenceLine`
 * returns only the FIRST matching producer line rather than every one —
 * rather than preserving every producer line found: unbounded preservation
 * of a widely-anchored pattern (`remote`, `fatal`, …) is what would reopen
 * the sentinel's size bound to vault-filename steering; one bounded,
 * producer-owned line each does not.
 *
 * Leads with a NEWLINE, not just the line itself: `formatPushFailure` glues
 * this return value directly onto `"push failed [<class>]: "` with no
 * separator, so without the leading `\n` a preserved line would sit
 * mid-line in the rendered sentinel — failing its own line-start anchor on
 * exactly the later re-read this exists to fix.
 */
function tailOutput(s: string, cap = 500): string {
  const trimmed = s.trim();
  // ASCII only: sanitizeSentinelContent maps anything outside \x20-\x7e to
  // "?", so a Unicode ellipsis would reach the operator as noise.
  if (trimmed.length <= cap) return trimmed;
  const tail = "..." + trimmed.slice(-cap);
  // Lifted from before the content refusal only: a line lifted from inside it
  // would land above the header in the sentinel, where a re-read trusts it.
  const hubReasons = hubReasonText(trimmed);
  const mustSurvive = [
    hubReasons.match(RATE_LIMIT_REJECTION_RE)?.[0],
    hubReasons.match(RETRY_WINDOW_RE)?.[0],
    transportEvidenceLine(trimmed),
  ]
    .filter((line): line is string => line !== undefined && !tail.includes(line));
  return mustSurvive.length > 0 ? `\n${mustSurvive.join("\n")}\n${tail}` : tail;
}

/**
 * Render a failure for the sentinel: `push failed [<class>]: <detail>`.
 * The bracketed class is the machine-readable half — `parseFailureClass`
 * reads it back for sync_status — and the detail is the tail of git's own
 * output, which is where the actionable line lives.
 */
// Exported for tests: this sentinel text is the ONLY diagnosis an agent gets
// for a background push failure, and #560 was a case of that text sending the
// reader to the wrong subsystem. The wording is behaviour, so it is tested.
export function formatPushFailure(outcome: SyncCommandOutcome, prefix = "push failed"): string {
  const cls = classifyPushFailure(outcome);
  const detail = tailOutput(outcomeMessage(outcome));
  // Appended AFTER tailOutput so truncation can never eat the remedy, and
  // after the bracketed class so parseFailureClass still reads the marker.
  return `${prefix} [${cls}]: ${detail}${spawnPathHint(cls, detail)}`;
}

/**
 * A pull's failure is useful operator detail, but a PushFailureClass does not
 * describe which pull recovery action is appropriate.  In particular, do not
 * persist a push-class marker for it: sync_status would otherwise present a
 * false push diagnosis for a pull-phase event (#542).
 */
function formatPullFailure(outcome: SyncCommandOutcome, prefix: string): string {
  return `${prefix}: ${tailOutput(outcomeMessage(outcome))}`;
}

/**
 * Extra sentence for the one failure class whose cause is invisible in the
 * underlying error text. `spawn schist ENOENT` says a name did not resolve; it
 * does not say against WHAT, and the answer — this server process's PATH,
 * which for a GUI/launchd-launched client excludes the ~/.local/bin that both
 * documented install methods write to — is not discoverable from the message.
 * In the #560 incident an agent read that bare line, went looking for a vault
 * or hub fault, and recorded a wrong diagnosis in its own memory.
 *
 * ASCII only: sanitizeSentinelContent maps every non-ASCII byte to "?" before
 * an agent reads the sentinel, so an em dash would arrive as mojibake (#238).
 * Scoped to ENOENT: EACCES means the binary WAS found, and advising a pin the
 * operator already has is the "remedy that cannot fix it" defect of #553.
 */
function spawnPathHint(cls: PushFailureClass, detail: string): string {
  if (cls !== "spawn-failed" || !/\bENOENT\b/.test(detail)) return "";
  return ". The schist CLI is not on this server process's PATH. Pin an absolute path " +
    "via SCHIST_BIN (and SCHIST_INGEST_BIN) in this MCP client's env, then restart the " +
    "client; `schist doctor` reports which clients are affected.";
}

/** Read the class marker back out of a sentinel written by formatPushFailure. */
export function parseFailureClass(contents: string): PushFailureClass | null {
  const match = /^[^[\]]*\[([a-z-]+)\]:/.exec(contents);
  if (!match) return null;
  const known: PushFailureClass[] = [
    "non-fast-forward", "acl-rejected", "rate-limited", "transport",
    "stale-git-state", "timeout", "spawn-failed", "other",
  ];
  return known.includes(match[1] as PushFailureClass) ? (match[1] as PushFailureClass) : null;
}

function pushFailureMessage(outcome: SyncCommandOutcome): string | null {
  if (outcome.error && outcome.code === undefined && outcome.signal === undefined && !outcome.timedOut) {
    return `push spawn failed: ${outcome.error}`;
  }
  if (outcome.timedOut) return "push timed out after 30000ms";
  if (outcome.code !== null && outcome.code !== undefined && outcome.code !== 0) {
    return `push exited with code ${outcome.code}`;
  }
  if (outcome.code === null && outcome.signal) {
    return `push killed by signal ${outcome.signal}`;
  }
  return null;
}

/** A locked abort's outcome; lockBusy / lockSkipped say why it did not run. */
type AbortOutcome = SyncCommandOutcome & { lockBusy?: string; lockSkipped?: string };

/**
 * `git rebase --abort` under the vault write lock (#724). `schist sync pull`
 * holds that lock for its whole rebase, so rebase state seen while the lock is
 * busy may be another process's live rebase, and aborting it would wreck that
 * pull. When the lock stays busy past the wait, the abort is skipped and
 * `lockBusy` names the holder; the caller's tree-state check then reports the
 * leftover state. No lock-taking child runs inside the lock.
 */
async function abortRebaseUnderVaultLock(
  vaultRoot: string,
): Promise<AbortOutcome> {
  try {
    return await withVaultLock(vaultRoot, vaultLockWaitMs(), (vlock) => {
      // A helper that died right after LOCKED leaves no lock to abort under.
      vlock.assertStillHeld();
      return runGit(vaultRoot, ["rebase", "--abort"], 5_000);
    });
  } catch (e) {
    if (e instanceof VaultLockTimeout) {
      // An unreported helper names no holder: do not say one holds the lock.
      return e.reported
        ? { ok: false, error: e.message, lockBusy: e.holder }
        : { ok: false, error: e.message, lockSkipped: e.message };
    }
    if (e instanceof VaultLockFailed) {
      return { ok: false, error: e.message, lockSkipped: e.message };
    }
    const lost = (e as { message?: unknown } | null)?.message;
    if (typeof lost === "string" && lost.startsWith("vault write lock lost")) {
      return { ok: false, error: lost, lockSkipped: lost };
    }
    throw e;
  }
}

/** The note on a `git rebase --abort` that did not finish, for a failure message. */
function abortNote(abort: AbortOutcome): string {
  if (abort.lockBusy !== undefined) {
    return ` (skipped: the vault write lock is held by ${abort.lockBusy}, possibly a live rebase)`;
  }
  if (abort.lockSkipped !== undefined) return ` (skipped: ${abort.lockSkipped})`;
  return abort.timedOut ? " (which timed out after 5s)" : "";
}

/**
 * One bounded pull-rebase-push for a spoke that is merely behind (#500).
 *
 * Returns null when the spoke recovered (caller clears the sentinel), or the
 * classified failure text to record otherwise. Refuses to act on a dirty tree
 * or mid-operation repo — rebasing either is how you turn a recoverable
 * divergence into a conflict a human has to untangle — and aborts the rebase
 * on conflict so the tree is left exactly as it was found.
 */
async function recoverDivergedSpoke(
  vaultRoot: string,
  originalOutcome: SyncCommandOutcome,
): Promise<InFlightSpokePushResult> {
  if (await hasStaleGitOperation(vaultRoot)) {
    return {
      outcome: originalOutcome,
      failure: "push failed [stale-git-state]: diverged from hub, but a git operation " +
        "is already in progress. Resolve it, then run sync_retry mode=pull-rebase-push",
    };
  }
  // --no-optional-locks: this runs in the background beside this server's
  // writes, and a plain status may take index.lock to write back a refreshed
  // index while a write is between `git add` and `git commit` (#719, #724).
  const status = await runGit(vaultRoot, ["--no-optional-locks", "status", "--porcelain"]);
  if (!status.ok) {
    // Don't report a probe failure as "dirty" — that names the wrong
    // condition AND the wrong remedy.
    return { outcome: status, failure: formatPushFailure(status, "diverged from hub, but git status failed") };
  }
  if ((status.stdout ?? "").trim().length > 0) {
    return {
      outcome: originalOutcome,
      failure: "push failed [non-fast-forward]: working tree dirty, so it was not " +
        "rebased. Commit or stash, then run sync_retry mode=pull-rebase-push",
    };
  }

  console.error("[schist] spoke diverged from hub; attempting one pull-rebase-push");
  const pull = await runSchistSync(vaultRoot, "pull", SYNC_RETRY_TIMEOUT_MS);
  if (!pull.ok) {
    // The tracked result carries this pull outcome, while its sentinel has no
    // PushFailureClass marker: a pull error must not be presented as a push
    // diagnosis to a concurrent sync_retry caller (#542).
    if (isRebaseConflict(pull)) {
      // "tree unchanged" was asserted unconditionally with the abort's
      // outcome discarded — the same unestablished claim #613 fixed in the
      // CLI's conflict branch, and likelier here because this abort is capped
      // at 5s against the CLI's 30s. The sentinel is the only diagnosis an
      // operator gets, so claiming it over a half-applied rebase sends them
      // to resolve a conflict in a tree whose state they were told wrong.
      //
      // The condition is the tree's ACTUAL state, not the abort's exit code.
      // `git rebase --abort` exits 128 with "fatal: no rebase in progress",
      // and that is the ORDINARY case here: `schist sync pull` already aborts
      // internally before returning, so this second abort usually has nothing
      // to do. Keying on a non-zero exit would print the scary message on
      // every routine conflict — trading a claim that is rarely wrong for one
      // that is usually wrong.
      const abort = await abortRebaseUnderVaultLock(vaultRoot);
      if (await hasStaleGitOperation(vaultRoot)) {
        return {
          outcome: pull,
          failure: "rebase conflict during auto-recovery, and the tree is still mid-operation after " +
          "`git rebase --abort`" +
          abortNote(abort) +
          " -- local state is NOT known unchanged. Clear it with " +
          "`git rebase --abort` in the vault, then sync_retry " +
          "mode=pull-rebase-push",
        };
      }
      return {
        outcome: pull,
        failure: "rebase conflict during auto-recovery (rebase aborted, tree unchanged). " +
          "Resolve manually, then run sync_retry mode=pull-rebase-push",
      };
    }
    return { outcome: pull, failure: formatPullFailure(pull, "pull-rebase during auto-recovery failed") };
  }

  // Only triggerSpokePush reaches this recovery, so it pushes like it does.
  const repush = await runSchistSync(vaultRoot, "push", SYNC_RETRY_TIMEOUT_MS, { noCommit: true });
  if (repush.ok) {
    console.error("[schist] spoke recovered: pull-rebase-push succeeded");
    return { outcome: repush, failure: null };
  }
  return { outcome: repush, failure: formatPushFailure(repush, "push after auto-recovery rebase failed") };
}

/** Fire-and-forget spoke push after a write. No-op for non-spoke vaults. */
export function triggerSpokePush(vaultRoot: string): void {
  // Coalesce: if a push for this vault is already running, the next
  // commit will be picked up by that in-flight child — skip spawn.
  if (inFlightSpokePushes.has(vaultRoot)) return;

  const spokeConfig = path.join(vaultRoot, ".schist", "spoke.yaml");
  fs.access(spokeConfig).then(() => {
    // Re-check inside the .then in case a concurrent caller raced through
    // the synchronous check above and we beat them to fs.access. Cheap.
    if (inFlightSpokePushes.has(vaultRoot)) return;

    const pushPromise = (async () => {
      const sentinelBeforePush = await readSyncErrorState(vaultRoot);
      // capture: true (#501). Discarding stderr here made every failure
      // class read as "push exited with code 1" in the sentinel, which is
      // both useless to an operator and unusable as a recovery signal.
      //
      let outcome = await runSchistSync(vaultRoot, "push", SYNC_RETRY_TIMEOUT_MS, { noCommit: true });

      let failure = pushFailureMessage(outcome) === null ? null : formatPushFailure(outcome);
      if (failure !== null && await hasStaleGitOperation(vaultRoot)) {
        console.error("[schist] spoke push failed with stale git state; retrying with sync push --force");
        const retry = await runSchistSync(vaultRoot, "push", SYNC_RETRY_TIMEOUT_MS, { force: true, noCommit: true });
        if (retry.ok) {
          outcome = retry;
          failure = null;
        } else {
          outcome = retry;
          failure = formatPushFailure(retry, "push failed after stale-state cleanup retry");
        }
      }

      // #500: a diverged spoke can never recover on its own — every
      // subsequent push fails the same way until a human runs
      // `sync_retry mode=pull-rebase-push`. That is provably the right move
      // for exactly one class, so make it automatic for that class only:
      // one bounded pull-rebase + one push, never a force-push, and only
      // from a clean tree with no git operation already in progress.
      if (failure !== null && classifyPushFailure(outcome) === "non-fast-forward") {
        const recovered = await recoverDivergedSpoke(vaultRoot, outcome);
        outcome = recovered.outcome;
        failure = recovered.failure;
      }

      if (failure === null) {
        await clearSyncErrorIfUnchanged(vaultRoot, sentinelBeforePush?.mtimeMs ?? null);
      } else {
        await writeSyncError(vaultRoot, failure);
      }
      return { outcome, failure };
    })().finally(() => {
      inFlightSpokePushes.delete(vaultRoot);
    });
    inFlightSpokePushes.set(vaultRoot, pushPromise);
  }).catch(() => {
    // Not a spoke vault — silent no-op
  });
}

/** Test-only: clear the in-flight push tracker. */
export function resetSpokePushTrackerForTesting(): void {
  inFlightSpokePushes.clear();
}

/**
 * Pull from hub before a read, with a hard timeout. Falls through silently on
 * failure so a flaky hub never blocks an agent read. Awaited but bounded.
 */
export async function maybeSpokePull(vaultRoot: string, timeoutMs = 5000): Promise<void> {
  const spokeConfig = path.join(vaultRoot, ".schist", "spoke.yaml");
  try {
    await fs.access(spokeConfig);
  } catch {
    return; // Not a spoke
  }
  // Implicit pull: skip it entirely while tracked files are dirty. It must
  // never stash the user's edits (its output is discarded and it is SIGKILLed
  // at 5s, so nobody would hear where they went), and a plain rebase would
  // only refuse anyway. A probe that fails also skips: the read falls through
  // to the local index, which is this function's documented failure mode.
  const dirty = await runGit(
    vaultRoot, ["--no-optional-locks", "status", "--porcelain", "--untracked-files=no"], Math.min(2_000, timeoutMs));
  if (!dirty.ok || (dirty.stdout ?? "").trim().length > 0) return;
  // --lock-timeout (#724): a pull that would wait on the vault write lock
  // and then start its rebase with little of the 5s left gets killed
  // mid-rebase, and the rebase state it leaves blocks every write until a
  // sync clears it. A busy lock now ends the pull before it touches anything,
  // and the read uses the tree as it is.
  const deadline = Date.now() + timeoutMs;
  const lockTimeoutS = String(Math.max(0, Math.min(PRE_READ_PULL_LOCK_WAIT_MS, timeoutMs / 2)) / 1000);
  const first = await runPrereadPull(vaultRoot, ["--lock-timeout", lockTimeoutS], timeoutMs);
  // A CLI older than --lock-timeout rejects it as a usage error; pull the old way.
  if (first.code === 2 && /unrecognized arguments:.*--lock-timeout/.test(first.stderr)) {
    const left = deadline - Date.now();
    if (left > 0) await runPrereadPull(vaultRoot, [], left);
  }
}

/** How long the pre-read pull waits for the vault write lock before skipping. */
const PRE_READ_PULL_LOCK_WAIT_MS = 1000;

/** One bounded `schist sync pull`; resolves with its exit code (null when killed) and stderr. */
function runPrereadPull(
  vaultRoot: string, extraArgs: string[], timeoutMs: number,
): Promise<{ code: number | null; stderr: string }> {
  return new Promise((resolve) => {
    const child = spawn(
      schistCliBin("schist"),
      ["--vault", vaultRoot, "sync", "pull", ...extraArgs],
      // stderr is read only to spot a usage error, so it is capped.
      { cwd: vaultRoot, stdio: ["ignore", "ignore", "pipe"], env: process.env, detached: true }
    );
    let stderr = "";
    child.stderr?.setEncoding("utf-8").on("data", (d: string) => {
      if (stderr.length < 4096) stderr += d;
    });
    // `detached: true` puts the child in its own process group. On timeout we
    // must signal the whole group (negative PID) — child.kill() only signals
    // the schist CLI process, leaving git-fetch/git-rebase grandchildren alive
    // with a live .git/index.lock. SIGTERM first, then SIGKILL after a short
    // grace in case git ignores SIGTERM mid-rebase.
    const killGroup = (sig: NodeJS.Signals): void => {
      if (child.pid === undefined) return;
      try { process.kill(-child.pid, sig); } catch { /* already dead */ }
    };
    const timer = setTimeout(() => {
      killGroup("SIGTERM");
      setTimeout(() => killGroup("SIGKILL"), 500);
      resolve({ code: null, stderr });
    }, timeoutMs);
    child.on("exit", (code) => {
      clearTimeout(timer);
      resolve({ code, stderr });
    });
    child.on("error", () => {
      clearTimeout(timer);
      resolve({ code: null, stderr });
    });
  });
}

async function isSpokeVault(vaultRoot: string): Promise<boolean> {
  try {
    await fs.access(path.join(vaultRoot, ".schist", "spoke.yaml"));
    return true;
  } catch {
    return false;
  }
}

async function runGit(vaultRoot: string, args: string[], timeoutMs = SYNC_STATUS_TIMEOUT_MS): Promise<SyncCommandOutcome> {
  return runCommand("git", args, { cwd: vaultRoot, timeoutMs, env: process.env, capture: true });
}

/**
 * The vault's current "ingest generation" — the HEAD commit SHA (#90). schist's
 * post-commit hook drops + rebuilds the vault DB on every commit, so a change in
 * HEAD is exactly the event that can reorder OFFSET-paginated rows. Vault-DB
 * cursor handlers stamp this into the cursor on issue and pass it on decode;
 * decodeCursor returns CURSOR_STALE when it has moved.
 *
 * Failure (no commits yet, git error) returns a stable sentinel. Both issue and
 * decode resolve the same sentinel, so an empty repo never produces a false
 * CURSOR_STALE; a transient git failure between pages conservatively reads as
 * stale (caller restarts) rather than silently serving a possibly-shifted page.
 */
async function vaultGeneration(vaultRoot: string): Promise<string> {
  const head = await runGit(vaultRoot, ["rev-parse", "HEAD"], SYNC_STATUS_TIMEOUT_MS);
  const sha = head.ok ? (head.stdout ?? "").trim() : "";
  return sha || "no-head";
}

function outcomeMessage(outcome: SyncCommandOutcome): string {
  // Every failure classifier reads this text with line-anchored `m`-flag
  // regexes, and in JavaScript `^` also matches after U+2028 and U+2029. The
  // hub echoes refused paths and ref names into its output, so a separator
  // inside one could start a forged "REJECTED: rate limit" line and make a
  // permanent refusal look retriable (#813). Git and the CLI break lines only
  // at \n, so show the separators escaped, as the hub does.
  const output = [outcome.stderr, outcome.stdout, outcome.error].filter(Boolean).join("\n").trim()
    .replace(/[\u2028\u2029]/g, (c) => `\\u${c.charCodeAt(0).toString(16)}`);
  if (output) return output;
  if (outcome.timedOut) return "command timed out";
  if (outcome.signal) return `command killed by signal ${outcome.signal}`;
  return `command exited with code ${outcome.code ?? "unknown"}`;
}

function ensureStringArray(value: unknown, field: string): string[] | ToolError {
  if (value === undefined) return [];
  // Non-empty required (#237): an empty-string scope element makes
  // matchesScopePath false for every vault id (ids never start with "/"),
  // silently returning an empty brief; empty note ids/refs are equally
  // meaningless in the other two fields.
  if (!Array.isArray(value) || value.some((item) => typeof item !== "string" || !item.trim())) {
    return { error: "VALIDATION_ERROR", message: `${field} must be an array of non-empty strings` };
  }
  return value;
}

function oneLine(text: string, cap = 180): string {
  // No frontmatter strip here: bodies stored in SQLite are already
  // frontmatter-free (Python ingest stores post.content), and FTS snippets
  // never carry a YAML block. A `/m`-flagged `^---...---` strip would instead
  // match Markdown horizontal rules in the body and silently delete content
  // between them (see #230).
  const cleaned = text
    .replace(/[#>*_`[\]()-]/g, " ")
    .replace(/\s+/g, " ")
    .trim();
  if (!cleaned) return "";
  return cleaned.length > cap ? cleaned.slice(0, cap - 1).trimEnd() + "…" : cleaned;
}

function matchesScopePath(id: string, scope: string[]): boolean {
  if (scope.length === 0) return true;
  return scope.some((prefix) => id === prefix || id.startsWith(`${prefix.replace(/\/$/, "")}/`));
}

function addTags(acc: Map<string, number>, tags: unknown): void {
  let parsed: unknown;
  try {
    parsed = typeof tags === "string" ? JSON.parse(tags) : tags;
  } catch {
    return;
  }
  if (!Array.isArray(parsed)) return;
  for (const tag of parsed) {
    if (typeof tag === "string" && tag.trim()) {
      acc.set(tag, (acc.get(tag) ?? 0) + 1);
    }
  }
}

type BriefNote = ComposeBriefResponse["related_notes"][number] & {
  tags: string[];
  annotation: string;
};

function briefNoteFromSearch(note: SearchResult, reason: string): BriefNote {
  return {
    id: note.id,
    title: note.title,
    reason,
    tags: note.tags,
    // Strip searchNotes' FTS5 highlight markers (<b>…</b>) before oneLine:
    // its markdown-char class blanks `>` but not `<`, so the markers would
    // otherwise leak into every topic-search annotation as `<b …< /b` noise.
    // See #236.
    annotation: oneLine(note.snippet.replace(/<\/?b>/g, "")) || note.title,
  };
}

function briefNoteFromNote(note: Note, reason: string): BriefNote {
  return {
    id: note.id,
    title: note.title,
    reason,
    tags: note.tags,
    annotation: oneLine(note.body) || note.title,
  };
}

/** @internal — exported for tests. */
export async function recentAddedPaths(
  vaultRoot: string,
  scope: string[]
): Promise<{ ok: boolean; rows: Array<{ path: string; commit: string }> }> {
  const outcome = await runGit(vaultRoot, [
    "log",
    "--since=24 hours ago",
    "--diff-filter=A",
    "--name-only",
    "--pretty=format:commit:%h",
    // -z (#699): without it git C-quotes any name with non-ASCII bytes,
    // quotes, tabs or backslashes (`"research/caf\303\251.md"`), which then
    // failed the scope match or showed as octal. With -z names are raw and
    // NUL-terminated; `core.quotePath=off` alone still quotes `"`, `\`, tab.
    "-z",
  ], 2_000);
  // Distinguish "git failed/timed out" from "no files added" (#238): the
  // 2s timeout fires exactly on the slow-git deployments where an agent
  // would otherwise trust an empty "Recent session context" section. One
  // failure IS an accurate "none": a repo with zero commits exits 128 with
  // "does not have any commits" — schist init always seeds a commit, but a
  // hand-rolled `git init` vault shouldn't read as "unavailable" forever.
  if (!outcome.ok) {
    const noCommitsYet = (outcome.stderr ?? "").includes("does not have any commits");
    return { ok: noCommitsYet, rows: [] };
  }
  if (!outcome.stdout) return { ok: true, rows: [] };

  // Shape with -z: `commit:<sha>\n<path>\0<path>\0`, then an extra \0
  // before the next commit's header. A header is recognized by the hex sha
  // and newline, so a file named `commit:…` is still a path. Names are not
  // trimmed: leading and trailing spaces are part of them.
  const rows: Array<{ path: string; commit: string }> = [];
  let commit = "";
  for (let token of outcome.stdout.split("\0")) {
    const header = /^commit:([0-9a-f]+)\n/.exec(token);
    if (header) {
      commit = header[1];
      token = token.slice(header[0].length);
    }
    if (!token) continue;
    if (matchesScopePath(token, scope)) rows.push({ path: token, commit });
    if (rows.length >= 8) break;
  }
  return { ok: true, rows };
}

/**
 * Does this failure come from the hub REFUSING the write (as opposed to
 * refusing the ref update)?
 *
 * Two traps, both hit in production (#501):
 *   - "push rejected by hub" is NOT an ACL signal. `sync.py` prints that
 *     wrapper for any push output containing "rejected", and git's
 *     non-fast-forward output always contains "! [rejected]" — so keying on
 *     it labelled every diverged spoke an ACL violation, marked it
 *     non-retriable in sync_retry, and made #500's auto-recovery unreachable.
 *   - the word "acl" is NOT a hub signal at all, in any form. No rejection
 *     path in `pre_receive.py` (nor sync.py's wrapper) prints it: the hub
 *     says "out-of-scope writes", "cannot determine push identity",
 *     "unknown identity", or the pinning message, and git wraps EVERY
 *     pre-receive refusal in "(pre-receive hook declined)" — which is what
 *     actually catches them all, including `failed to load vault.yaml`.
 *     Meanwhile git echoes the remote URL on essentially every failure, so
 *     matching the word only ever misfires. It went bare substring
 *     ("oracle" matched) -> `\bacl\b` (still matched a host named
 *     `acl.internal`, #535) -> gone. A transport blip against such a host
 *     was marked non-retriable, so #500's recovery never fired and the
 *     operator was told to check ACLs while the real fix was to wait.
 */
function isAclRejection(outcome: SyncCommandOutcome): boolean {
  const text = outcomeMessage(outcome).toLowerCase();
  return (
    HUB_REFUSAL_RE.test(text) ||
    SHELL_REFUSAL_RE.test(text) ||
    text.includes("pre-receive hook declined")
  );
}

/**
 * Mirrors `PULL_AUTOSTASH_CONFLICT_PREFIX` in `cli/schist/git_ops.py` (pinned
 * by a parity test). `schist sync pull` uses `git pull --rebase --autostash`;
 * when the rebase succeeds but the user's stashed edits will not re-apply,
 * the CLI saves them in the git stash, resets the tree, and fails with this
 * line. Its text says "conflict", so isRebaseConflict would misreport a
 * COMPLETED rebase as a rebase conflict — test this first.
 */
export const PULL_AUTOSTASH_CONFLICT_PREFIX =
  "Pulled, but your uncommitted edits conflict with the incoming changes";

function isAutostashConflict(outcome: SyncCommandOutcome): boolean {
  // Line-anchored on the producer's token (the CLI prints it after "Error: "),
  // so a vault file NAME carrying the phrase cannot reach this branch.
  return outcomeMessage(outcome).split("\n").some((line) =>
    line.replace(/^Error: /, "").startsWith(PULL_AUTOSTASH_CONFLICT_PREFIX));
}

function isRebaseConflict(outcome: SyncCommandOutcome): boolean {
  const text = outcomeMessage(outcome).toLowerCase();
  return text.includes("conflict") || text.includes("could not apply") || text.includes("rebase --abort");
}

/**
 * One classifier, one answer (#534) — extended to retriability (#539): a
 * rate limit is only retriable if WAITING can clear it. The hub names its two
 * limits in the rejection line: `git_syncs_per_hour` is a sliding window;
 * `notes_per_sync` is stateless, so repeating the same push cannot help.
 * Use that producer-owned reason first (#540), independent of whether the
 * hub emits the separate `Retry after:` sentence. The latter remains a
 * fallback for older, already-truncated sentinels with no preserved reason.
 *
 * `text` is deliberately whatever the caller has on hand — the full live
 * `outcomeMessage`, or a stored sentinel's (now truncation-preserved, #539)
 * `contents` — so a later re-read of the sentinel reproduces the SAME
 * verdict `sync_retry` gave when it was live, instead of the class alone
 * silently discarding the window evidence.
 *
 * #643: the original formula ("everything but acl-rejected and windowless
 * rate-limited") predates the write-gate's per-class remedies (#636/#642)
 * and never accounted for classes where `sync_retry` is structurally unable
 * to help. `spawn-failed` re-spawns the same missing binary; `stale-git-
 * state` calls `runSchistSync` without `force` (only `triggerSpokePush`'s
 * own internal retry ever passes it), so a still-live rebase/merge/lock
 * fails it identically. Both need `retriable: false` so an agent reading
 * `sync_status` before ever calling `sync_retry` doesn't loop on either.
 */
function isRetriableFailure(cls: PushFailureClass, text: string): boolean {
  if (cls === "acl-rejected" || cls === "spawn-failed" || cls === "stale-git-state") return false;
  if (cls === "rate-limited") {
    const hubReasons = hubReasonText(text);
    const limit = RATE_LIMIT_REJECTION_RE.exec(hubReasons)?.[1]?.toLowerCase();
    if (limit === "git_syncs_per_hour") return true;
    if (limit === "notes_per_sync") return false;
    return RETRY_WINDOW_RE.test(hubReasons);
  }
  return true;
}

function syncFailureResponse(
  mode: SyncRetryResponse["mode"],
  phase: SyncRetryResponse["phase"],
  outcome: SyncCommandOutcome,
): SyncRetryResponse {
  // Derive from classifyPushFailure, NOT from isAclRejection directly (#534).
  // classifyPushFailure tests the specific hub reasons BEFORE the generic ACL
  // matcher precisely because a rate-limit rejection also arrives wrapped in
  // "pre-receive hook declined"; calling isAclRejection here bypassed that
  // ordering, so a rate-limited retry was reported `retriable: false,
  // reason: "ACL violation"` — non-retriable and mis-attributed, when it in
  // fact clears itself after the window. One classifier, one answer.
  const failureClass = classifyPushFailure(outcome);
  const acl = failureClass === "acl-rejected";
  const nonRetriableRateLimit =
    failureClass === "rate-limited" && !isRetriableFailure(failureClass, outcomeMessage(outcome));
  return {
    ok: false,
    mode,
    phase,
    retriable: isRetriableFailure(failureClass, outcomeMessage(outcome)),
    // Push phase only, and for ONE narrow reason: types.ts invites the agent
    // to pick its next MODE from this field, and a push class does not name a
    // pull's next move — a pull reported `non-fast-forward` would route
    // straight back to pull-rebase-push, forever.
    //
    // This is NOT what keeps a pull from being mislabelled. `retriable` and
    // `reason` are still computed from the same classifier on every phase, so
    // suppressing the field would only have hidden the evidence for an equally
    // wrong verdict. What fixes that is anchoring the matchers on hub-owned
    // tokens at line start (HUB_REFUSAL_RE, SHELL_REFUSAL_RE), so interleaved
    // note paths and commit subjects cannot reach them at all — on either
    // phase. The old loose `identity` + `rejected` conjunction is what made a
    // pull come back "acl-rejected"; it is gone rather than suppressed.
    ...(phase === "push" ? { failure_class: failureClass } : {}),
    reason: acl
      ? "ACL violation"
      : nonRetriableRateLimit
        ? "Rate limit (no retry window)"
        : (outcome.timedOut ? "Timeout" : "Command failed"),
    message: outcomeMessage(outcome),
    code: outcome.code ?? undefined,
    signal: outcome.signal ?? undefined,
    timed_out: outcome.timedOut,
  };
}

// Basename patterns of OS/editor litter the ignore guard warns about and
// skips instead of hard-failing (#388) — a hub admin ignoring `.DS_Store`
// must not brick every macOS spoke. Keep textually identical to
// IGNORE_GUARD_JUNK_BASENAMES in cli/schist/git_ops.py so the CLI guard and
// this sync_status probe always agree on what blocks a push; a drift test
// in tests/tools.test.ts pins the two lists together.
export const IGNORE_GUARD_JUNK_BASENAMES = [".DS_Store", "Thumbs.db", "desktop.ini", "*~"] as const;

function isJunkBasename(filePath: string): boolean {
  // Ignored *directories* surface from the porcelain probe with a trailing
  // slash; their basename is then "" which matches nothing — directories are
  // never junk-skipped. Mirrors cli/schist/git_ops.py _is_junk_basename.
  // A basename match is only a CANDIDATE — confirmedJunk must attribute the
  // exclusion to a junk-shaped .gitignore pattern before it stops blocking.
  const base = filePath.slice(filePath.lastIndexOf("/") + 1);
  return IGNORE_GUARD_JUNK_BASENAMES.some((pattern) =>
    pattern === "*~" ? base.endsWith("~") : base === pattern,
  );
}

// True when a .gitignore PATTERN is itself a junk-allowlist entry. Strips
// the anchoring prefix (a leading "/" or "**/") and any trailing "/", then
// requires exact equality: "*~" and "**/.DS_Store" are junk-shaped;
// "secret*" and "research/.DS_Store" are not. Mirrors
// cli/schist/git_ops.py _is_junk_shaped_pattern.
function isJunkShapedPattern(pattern: string): boolean {
  let p = pattern;
  if (p.startsWith("**/")) p = p.slice(3);
  else if (p.startsWith("/")) p = p.slice(1);
  p = p.replace(/\/+$/, "");
  return (IGNORE_GUARD_JUNK_BASENAMES as readonly string[]).includes(p);
}

/**
 * Subset of junk-basename candidates whose exclusion `git check-ignore
 * --verbose` attributes to a junk-shaped .gitignore pattern (#388 review).
 * Mirrors cli/schist/git_ops.py _confirmed_junk: classification is by
 * CAUSE, not name — `secret*` matching `secret-plan~` is a content rule
 * silently eating a note, so that file must keep counting as blocking.
 *
 * On probe failure the unconfirmed candidates stay BLOCKING (returns an
 * empty set) — the opposite of the porcelain probe's availability-over-
 * strictness stance, because by this point ignored files are KNOWN to
 * exist and guessing "junk" is exactly the silent drop being guarded.
 */
async function confirmedJunk(vaultRoot: string, candidates: string[]): Promise<Set<string>> {
  if (candidates.length === 0) return new Set();
  // -z: NUL-separated <source> <linenum> <pattern> <pathname> records —
  // nothing is C-quoted. git only accepts -z with --stdin, so candidates
  // go on stdin (NUL-terminated) rather than argv. Exit 0 = >=1 path
  // ignored (expected: porcelain said ALL are); 1 = none; 128 = error.
  // runCommand treats non-zero as !ok, which correctly confirms nothing
  // for both failure shapes.
  // binary (#705): candidates are exact bytes from the porcelain probe and
  // go back to check-ignore unchanged, and the records come back whole.
  const probe = await runCommand(
    "git",
    ["check-ignore", "--verbose", "--stdin", "-z"],
    {
      cwd: vaultRoot,
      timeoutMs: SYNC_STATUS_TIMEOUT_MS,
      env: process.env,
      capture: true,
      stdin: candidates.join("\0") + "\0",
      binary: true,
    },
  );
  if (!probe.ok) return new Set();
  const fields = (probe.stdout ?? "").split("\0");
  const confirmed = new Set<string>();
  // The trailing NUL leaves a final "" element; walk whole 4-field records.
  for (let i = 0; i + 3 < fields.length; i += 4) {
    const pattern = fields[i + 2];
    const pathname = fields[i + 3];
    if (isJunkShapedPattern(pattern)) confirmed.add(pathname);
  }
  return new Set(candidates.filter((c) => confirmed.has(c)));
}

// Characters that make a pathspec a glob or give it magic (`:/` is the whole
// tree). Twin of cli/schist/git_ops.py _PATHSPEC_SPECIAL_CHARS.
const PATHSPEC_SPECIAL_CHARS = [":", "*", "?", "[", "\\"];

/** The `global` scope directories a parsed schist.yaml names, or null when it
 *  is not a mapping with a `directories` list. Twin of cli/schist/git_ops.py
 *  scope_dirs_from_config, pinned by schema/global-scope-dirs-parity.json:
 *  each entry counts by its first path segment (as ingest does), and a
 *  segment that is absolute, `..`, dot-prefixed or carries a pathspec special
 *  character is dropped. Duplicates are merged, first occurrence first. */
export function scopeDirsFromConfig(raw: unknown): string[] | null {
  if (raw === null || typeof raw !== "object" || Array.isArray(raw)) return null;
  const dirs = (raw as Record<string, unknown>).directories;
  if (!Array.isArray(dirs)) return null;
  const kept: string[] = [];
  for (const entry of dirs) {
    const d = String(entry).replace(/\/+$/, "");
    if (d === "") continue;
    // Python's PurePosixPath(d).parts[0]: "/" for an absolute path, else the
    // first segment once empty and "." segments are dropped.
    const top = d.startsWith("/") ? "/" : d.split("/").find((p) => p !== "" && p !== ".");
    if (top === undefined) continue;
    if (top === "/" || top === ".." || top.startsWith(".")) continue;
    if (PATHSPEC_SPECIAL_CHARS.some((c) => top.includes(c))) continue;
    if (!kept.includes(top)) kept.push(top);
  }
  return kept;
}

/** cli/schist/git_ops.py _global_scope_dirs: the vault's schist.yaml list,
 *  or the packaged canonical list when it has none (or none usable). */
async function globalScopeDirs(vaultRoot: string): Promise<readonly string[]> {
  let configured: string[] | null = null;
  try {
    configured = scopeDirsFromConfig(
      yamlLoad(await fs.readFile(path.join(vaultRoot, "schist.yaml"), "utf-8")),
    );
  } catch {
    configured = null;
  }
  return configured && configured.length > 0 ? configured : loadCanonicalDirectories();
}

/** Pathspecs the spoke's scope stages — mirrors cli/schist/git_ops.py
 *  _scope_targets so the probe below looks at exactly what `schist sync push`
 *  stages. Returns [] when the vault isn't a spoke or spoke.yaml is
 *  unreadable (probe is then skipped). */
async function spokeScopeTargets(vaultRoot: string): Promise<string[]> {
  try {
    const raw = yamlLoad(
      await fs.readFile(path.join(vaultRoot, ".schist", "spoke.yaml"), "utf-8"),
    ) as Record<string, unknown> | null;
    const scope = raw && typeof raw.scope === "string" ? raw.scope : "";
    if (!scope) return [];
    // Unlike git_ops._global_scope_targets, no existence/tracked or sparse
    // cone filtering: `git status` accepts pathspecs that match nothing or
    // lie outside the cone (exit 0), so passing every configured dir is
    // equivalent and cheaper.
    if (scope === "global") return (await globalScopeDirs(vaultRoot)).map((d) => `${d}/`);
    return [scope.replace(/\/+$/, "") + "/"];
  } catch {
    return [];
  }
}

/** The `!! <path>` entries of `git status --porcelain -z` output — twin of
 *  cli/schist/git_ops.py _ignored_paths_from_porcelain_z. Entries are
 *  NUL-terminated `XY <path>`; a rename/copy (`R`/`C` in either column) is
 *  followed by one more token, the original path, which must be skipped. */
/** A path held as exact bytes (runCommand `binary`), decoded for display. */
function displayPath(bytes: string): string {
  return Buffer.from(bytes, "latin1").toString("utf-8");
}

export function ignoredPathsFromPorcelainZ(raw: string): string[] {
  const tokens = raw.split("\0");
  const ignored: string[] = [];
  for (let i = 0; i < tokens.length; i++) {
    const tok = tokens[i];
    if (tok.length < 4) continue;
    if (tok.startsWith("!! ")) ignored.push(tok.slice(3));
    else if ("RC".includes(tok[0]) || "RC".includes(tok[1])) i++;
  }
  return ignored;
}

/**
 * #388: the same ignored-files probe the CLI ignore guard runs
 * (cli/schist/git_ops.py ignored_scope_files), minus confirmed junk.
 * Non-empty means `schist sync push` would hard-fail (#361) even though
 * plain `git status --porcelain` — and thus clean_working_tree — omits
 * ignored files entirely. Porcelain-probe failures return []
 * (availability over strictness, same as the CLI guard).
 */
async function blockingIgnoredScopeFiles(vaultRoot: string): Promise<string[]> {
  const targets = await spokeScopeTargets(vaultRoot);
  if (targets.length === 0) return [];
  // -z, as in the CLI probe (#698): porcelain v1 double-quotes a name with a
  // space, newline or `"` even under core.quotePath=off, and keeping those
  // quotes hid `*~` from isJunkBasename.
  //
  // binary (#705): the whole listing, as exact bytes. A UTF-8 decode turned a
  // name that is not UTF-8 into U+FFFD, so check-ignore was asked about a
  // different path, and the 12,000-char display cap cut the listing.
  const probe = await runCommand(
    "git",
    ["status", "--porcelain", "-z", "--ignored=matching", "--", ...targets],
    { cwd: vaultRoot, timeoutMs: SYNC_STATUS_TIMEOUT_MS, env: process.env, capture: true, binary: true },
  );
  if (!probe.ok) return [];
  const ignored = ignoredPathsFromPorcelainZ(probe.stdout ?? "");
  // Two-step junk classification, same as the CLI guard: basename shape
  // only nominates a candidate; the exclusion must also be attributed to a
  // junk-shaped pattern. Common path (no junk-looking files) pays nothing.
  const confirmed = await confirmedJunk(vaultRoot, ignored.filter(isJunkBasename));
  return ignored.filter((p) => !confirmed.has(p)).map(displayPath);
}

export async function sync_status(vaultRoot: string): Promise<SyncStatusResponse | ToolError> {
  try {
    const isSpoke = await isSpokeVault(vaultRoot);
    const clean = await runGit(vaultRoot, ["--no-optional-locks", "status", "--porcelain"], SYNC_STATUS_TIMEOUT_MS);
    const head = await runGit(vaultRoot, ["rev-parse", "--short", "HEAD"], SYNC_STATUS_TIMEOUT_MS);
    const sentinel = await readSyncErrorState(vaultRoot);

    if (!head.ok) {
      return { error: "GIT_ERROR", message: outcomeMessage(head), details: head } satisfies ToolError;
    }

    let hubHead: string | null = null;
    let ahead: number | null = null;
    let behind: number | null = null;
    let hubError: string | undefined;

    const upstream = await runGit(vaultRoot, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], SYNC_STATUS_TIMEOUT_MS);
    if (upstream.ok) {
      const fetch = await runGit(vaultRoot, ["fetch", "--quiet"], SYNC_STATUS_TIMEOUT_MS);
      if (fetch.ok) {
        const remoteHead = await runGit(vaultRoot, ["rev-parse", "--short", "@{u}"], SYNC_STATUS_TIMEOUT_MS);
        const aheadCount = await runGit(vaultRoot, ["rev-list", "--count", "@{u}..HEAD"], SYNC_STATUS_TIMEOUT_MS);
        const behindCount = await runGit(vaultRoot, ["rev-list", "--count", "HEAD..@{u}"], SYNC_STATUS_TIMEOUT_MS);
        if (remoteHead.ok) hubHead = remoteHead.stdout?.trim() || null;
        if (aheadCount.ok) ahead = Number.parseInt(aheadCount.stdout?.trim() ?? "", 10);
        if (behindCount.ok) behind = Number.parseInt(behindCount.stdout?.trim() ?? "", 10);
        if (!Number.isFinite(ahead)) ahead = null;
        if (!Number.isFinite(behind)) behind = null;
      } else {
        hubError = outcomeMessage(fetch);
      }
    } else {
      hubError = outcomeMessage(upstream);
    }

    // #388: clean_working_tree can read true while a push would still
    // hard-fail on an ignored-only change — report that skew explicitly.
    const blockingIgnored = isSpoke ? await blockingIgnoredScopeFiles(vaultRoot) : [];

    return {
      is_spoke: isSpoke,
      spoke_head: head.stdout?.trim() ?? "",
      hub_head: hubHead,
      ahead,
      behind,
      last_sync_error: sentinel
        ? {
            timestamp: sentinel.timestamp,
            contents: sentinel.contents,
            failure_class: sentinel.failure_class ?? null,
            retriable: sentinel.failure_class
              ? isRetriableFailure(sentinel.failure_class, sentinel.contents)
              : null,
          }
        : null,
      clean_working_tree: clean.ok ? (clean.stdout ?? "").trim().length === 0 : false,
      blocked_by_ignored: blockingIgnored.length > 0,
      blocking_ignored_paths: blockingIgnored.slice(0, 10),
      hub_error: hubError,
    };
  } catch (e: unknown) {
    return normalizeError(e);
  }
}

export async function sync_retry(
  vaultRoot: string,
  args: { owner?: string; mode?: unknown },
): Promise<SyncRetryResponse | ToolError> {
  try {
    validateOwner(args.owner as string);
    if (args.mode !== "push-only" && args.mode !== "pull-rebase-push") {
      return {
        error: "INVALID_ARG",
        message: "sync_retry requires mode='push-only' or mode='pull-rebase-push'",
      } satisfies ToolError;
    }
    const mode = args.mode;
    if (!(await isSpokeVault(vaultRoot))) {
      return { error: "INVALID_ARG", message: "sync_retry is only available for spoke vaults" } satisfies ToolError;
    }

    const sentinel = await readSyncErrorState(vaultRoot);
    const originalMtimeMs = sentinel?.mtimeMs ?? null;
    const inFlight = inFlightSpokePushes.get(vaultRoot);
    if (inFlight) {
      const tracked = await inFlight;
      if (tracked.failure === null) {
        return {
          ok: true,
          mode,
          phase: "push",
          retriable: false,
          message: "Existing in-flight push completed successfully.",
          cleared_last_sync_error: await clearSyncErrorIfUnchanged(vaultRoot, originalMtimeMs),
          awaited_in_flight: true,
        };
      }
      const failureClass = parseFailureClass(tracked.failure);
      if (failureClass !== null) {
        return {
          ok: false,
          mode,
          phase: "await-in-flight",
          retriable: isRetriableFailure(failureClass, tracked.failure),
          failure_class: failureClass,
          reason: failureClass === "acl-rejected"
            ? "ACL violation"
            : failureClass === "rate-limited" && !isRetriableFailure(failureClass, tracked.failure)
              ? "Rate limit (no retry window)"
              : (tracked.outcome.timedOut ? "Timeout" : "Command failed"),
          message: tracked.failure,
          code: tracked.outcome.code ?? undefined,
          signal: tracked.outcome.signal ?? undefined,
          timed_out: tracked.outcome.timedOut,
          awaited_in_flight: true,
        };
      }
      // Pull-phase failures deliberately have no PushFailureClass marker.
      const response = syncFailureResponse(mode, "await-in-flight", tracked.outcome);
      const conflict = isRebaseConflict(tracked.outcome);
      return {
        ...response,
        // Recovery's terminal diagnosis (including whether abort left the
        // tree mid-operation) is the same text written to the sentinel.
        message: tracked.failure,
        ...(conflict ? { retriable: false, reason: tracked.failure } : {}),
        awaited_in_flight: true,
      };
    }

    // Hold writeMutex while the CLI children pull and push (#724): they take
    // the vault flock themselves, so a concurrent MCP write must not interleave
    // with a rebase. Acquired after the in-flight await above, which may itself
    // be waiting on the vault lock. A busy mutex rejects with
    // WRITE_TIMEOUT, which normalizeError turns into the tool error. Never
    // withVaultLock around the children: they would wait on our own flock.
    // Only the conflict path's lone `rebase --abort` takes it.
    const releaseWrites = await writeMutex.acquire();
    try {
      if (mode === "pull-rebase-push") {
        // The one MCP pull an agent explicitly asks for, so the one that may
        // autostash. Its 30s cap can still SIGKILL a slow pull mid-rebase; the
        // stashed edits then sit in the rebase state, and the next sync's
        // cleanup (`rebase --abort`, or `--quit` which keeps them in the stash
        // list) hands them back.
        const pull = await runSchistSync(vaultRoot, "pull", SYNC_RETRY_TIMEOUT_MS, { autostash: true });
        if (!pull.ok) {
          if (isAutostashConflict(pull)) {
            // The rebase completed; only the user's uncommitted edits did not
            // re-apply, and the CLI saved them in the git stash. No push here:
            // the caller must learn where the edits went before anything else
            // moves. Retriable only when the CLI's reset actually left the tree
            // clean — read from the tree, not the message, as #613 does.
            const unmerged = await runGit(vaultRoot, ["ls-files", "--unmerged"], 5_000);
            const clean = unmerged.ok && (unmerged.stdout ?? "").trim().length === 0;
            return {
              ...syncFailureResponse(mode, "pull-rebase", pull),
              retriable: clean,
              reason: clean
                ? "Pulled, but uncommitted edits conflicted with the incoming changes; " +
                  "they are saved in the git stash (`git stash pop` in the vault to " +
                  "restore and resolve). Run sync_retry again to push."
                : "Pulled, but uncommitted edits conflicted with the incoming changes " +
                  "and the working tree still has unmerged files; resolve them by hand " +
                  "(see `git stash list`) before syncing again.",
            };
          }
          if (isRebaseConflict(pull)) {
            // Same discarded outcome as the background path above (#613), and
            // the same state check rather than the abort's exit code. `reason`
            // is what the caller acts on, so a tree left mid-operation has to
            // change it: "Rebase conflict" alone reads as "your tree is fine,
            // go resolve the conflict", when the first thing needed is clearing
            // the leftover state.
            // Under the vault lock: writeMutex is already held, which is
            // the required order (writeMutex, then the vault lock).
            const abort = await abortRebaseUnderVaultLock(vaultRoot);
            const stillDirty = await hasStaleGitOperation(vaultRoot);
            return {
              ...syncFailureResponse(mode, "pull-rebase", pull),
              retriable: false,
              reason: stillDirty
                ? "Rebase conflict, and the tree is still mid-operation after " +
                  "`git rebase --abort`" +
                  abortNote(abort) +
                  " -- local state is NOT known unchanged"
                : "Rebase conflict",
            };
          }
          return syncFailureResponse(mode, "pull-rebase", pull);
        }
      }

      const push = await runSchistSync(vaultRoot, "push", SYNC_RETRY_TIMEOUT_MS);
      if (!push.ok) {
        // Same format as the background path (#501): an operator reading the
        // sentinel shouldn't be able to tell which code path wrote it, and
        // sync_status's failure_class must parse either one.
        await writeSyncError(vaultRoot, formatPushFailure(push, "retry push failed"));
        return syncFailureResponse(mode, "push", push);
      }

      return {
        ok: true,
        mode,
        phase: "push",
        retriable: false,
        message: "Sync retry completed successfully.",
        cleared_last_sync_error: await clearSyncErrorIfUnchanged(vaultRoot, originalMtimeMs),
      };
    } finally {
      releaseWrites();
    }
  } catch (e: unknown) {
    return normalizeError(e);
  }
}

/**
 * search_notes tool handler. Runs the cursor pipeline:
 *
 *   canonicalizeQueryHash → (cursor decode + binding OR identical-query
 *   refusal) → SQL fetch (limit+1, with id-ASC tiebreaker in sqlite-reader)
 *   → recordIssued + issueCursor on capped results → { results, cursor? }.
 *
 * No verbose mode — per spec, full bodies are obtained via `get_note`, which
 * is already an explicit two-step protocol. The FTS5 `snippet()` column on
 * each row is fixed-size and adequate for the search-result surface.
 */
export async function search_notes(
  vaultRoot: string,
  args: {
    query: string;
    limit?: number;
    status?: string;
    tags?: string[];
    scope?: string;
    owner?: string;
    confidence?: "low" | "medium" | "high";
    cursor?: string;
  }
): Promise<SearchNotesResponse | ToolError> {
  const TOOL_NAME = "search_notes" as const;

  if (args.confidence !== undefined && !["low", "medium", "high"].includes(args.confidence)) {
    return {
      error: "VALIDATION_ERROR",
      message: `confidence must be one of: low, medium, high (got "${args.confidence}")`,
    };
  }

  // Step 1: canonicalizeQueryHash. resolveActiveOwner threads per-call
  // `args.owner` first (sqlite-reader's scope=inherit resolution order),
  // then env (NAME → ID → ""). Unified across all 5 cursor handlers via #115.
  const activeOwner = resolveActiveOwner(args.owner);
  // #483: tags are stored normalized (no leading #), so filter on the same form.
  let filterTags: string[] | undefined;
  if (args.tags != null) {
    const tagsError = validateTags(args.tags, "tags");
    if (tagsError !== null) return tagsError;
    filterTags = normalizeTags(args.tags);
  }
  // #936: hash the tags the SQL runs with, so `#foo` and `foo` are one query
  // for cursor binding and the identical-query refusal.
  const ch = canonicalizeQueryHash(
    (filterTags !== undefined ? { ...args, tags: filterTags } : args) as Record<string, unknown>,
    activeOwner,
  );
  if (!ch.ok) return ch.error;
  const queryHash = ch.queryHash;

  // Step 2: Cursor decoding + queryHash binding check. Spec: "Cursor binding
  // to queryHash" — current call's computed queryHash MUST equal the cursor's
  // encoded queryHash. Mismatch → CURSOR_QUERY_MISMATCH (distinct from
  // CURSOR_INVALID_SIGNATURE, which is HMAC-fail = secret rotated on restart).
  // Ingest generation for cursor staleness (#90): a commit between pages
  // rebuilds the vault DB and reorders OFFSET rows. Resolve once for both
  // decode (reject a cursor from an older generation) and issue.
  const generation = await vaultGeneration(vaultRoot);
  let offset = 0;
  let consumingCursor = false;
  if (typeof args.cursor === "string" && args.cursor.length > 0) {
    const d = decodeCursor(args.cursor, TOOL_NAME, generation);
    if (!d.ok) return d.error;
    if (d.queryHash !== queryHash) {
      return {
        error: "CURSOR_QUERY_MISMATCH",
        message: "cursor was issued for a different query — restart pagination from page 1",
      };
    }
    offset = d.offset;
    consumingCursor = true;
  }

  // Step 3: Identical-query refusal (only when no cursor was presented).
  // verboseEnabled is always false here — search_notes has no verbose mode.
  // vaultRoot is part of the LRU key (#113) so multi-vault deployments don't
  // see one vault's refusal block another vault's identical query.
  if (!consumingCursor) {
    const refusal = checkRefusal({
      tool: TOOL_NAME,
      queryHash,
      owner: activeOwner,
      vaultRoot,
      verboseEnabled: false,
    });
    if (refusal.refuse) return refusal.error;
  }

  // Step 4: SQL fetch with limit + 1 to detect hasMore. Default 20, cap 100.
  // validateLimit (#108) handles non-numeric / NaN / fractional / out-of-range.
  const effectiveLimit = validateLimit(args.limit, 20, 100);

  let rows: import("./types.js").SearchResult[];
  try {
    rows = sqliteReader.searchNotes(vaultRoot, args.query, {
      limit: effectiveLimit + 1,
      status: args.status,
      tags: filterTags,
      scope: args.scope,
      owner: args.owner,
      confidence: args.confidence,
      offset,
    });
  } catch (e: unknown) {
    return normalizeError(e, "INGEST_ERROR");
  }

  const hasMore = rows.length > effectiveLimit;
  const pageRows = hasMore ? rows.slice(0, effectiveLimit) : rows;

  // Step 5: Cursor issuance + recordIssued. Carve-out (#114): only fires
  // when this page was capped — an identical query that returned <= the
  // requested limit has no next page to capture, so refusing the same query
  // again would prevent legitimate re-reads with no UX benefit. Spec intent
  // is "blind retries that would burn context are refused"; a fully-served
  // query isn't a blind retry.
  let cursor: string | undefined;
  if (hasMore) {
    recordIssued({
      tool: TOOL_NAME,
      queryHash,
      owner: activeOwner,
      vaultRoot,
      verboseEnabled: false,
    });
    cursor = issueCursor({
      tool: TOOL_NAME,
      queryHash,
      offset: offset + effectiveLimit,
      generation,
    });
  }

  const response: SearchNotesResponse = { results: pageRows };
  if (cursor !== undefined) response.cursor = cursor;
  return response;
}

/**
 * A frontmatter scalar as the string the get_note output schema declares.
 *
 * YAML types its scalars: `date: 2026-09-24` parses to a Date and `title: 2026`
 * to a number. Cast `as string` and passed through, a Date is serialised as
 * "2026-09-24T00:00:00.000Z" (not the "2026-09-24" search_notes and the index
 * return for the same note) and a number stays a number. A value at exactly
 * midnight UTC, which is how YAML reads a date-only value, becomes the
 * date-only string the index and the write paths use; any other Date keeps its
 * full ISO timestamp rather than silently losing the time.
 *
 * Only the date-only case matches the index. The index stores Python `str()`
 * of the parsed value ("2026-09-24 10:30:00+00:00" for a timestamp) and ingest
 * skips a non-string title in favour of a fallback; this tool is file-first and
 * does neither.
 */
function frontmatterString(value: unknown): string {
  if (typeof value === "string") return value;
  if (value instanceof Date) {
    if (Number.isNaN(value.getTime())) return "";
    const iso = value.toISOString();
    return iso.endsWith("T00:00:00.000Z") ? iso.split("T")[0] : iso;
  }
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  return "";
}

/** The string entries of a frontmatter list; anything else is not a list of strings. */
function stringEntries(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((v): v is string => typeof v === "string") : [];
}

export async function get_note(
  vaultRoot: string,
  args: { id: string },
  config: VaultConfig
): Promise<unknown> {
  try {
    // #488: apply the same id guard the write tools use. Without it, get_note
    // read any path that merely resolved inside the vault — including
    // `.schist/schist.db`, `vault.yaml`, and dot-prefixed segments — because
    // containment alone never enforced note-directory membership or `.md`
    // shape. validateNoteId is config-aware, so it pins both.
    const idError = validateNoteId(args.id, config);
    if (idError !== null) return idError;

    const filePath = path.join(vaultRoot, args.id);
    const absVaultRoot = path.resolve(vaultRoot);
    const absFilePath = path.resolve(filePath);
    if (!absFilePath.startsWith(absVaultRoot + path.sep)) {
      return { error: "PATH_TRAVERSAL", message: "Note path is outside vault root" } satisfies ToolError;
    }

    // The lexical check above resolves ".." but does NOT follow symlinks, so a
    // symlink planted anywhere along the path could disclose its target (#480).
    // Resolve symlinks ONCE with realpath, verify containment against that
    // resolved path, then read the RESOLVED path — content and the check must
    // come from a single resolution or a symlink swapped between them races
    // (TOCTOU). Same realpath containment the write tools have used since #323;
    // this is the read-side parity fix, and get_note is the one read tool with
    // no owner parameter.
    //
    // #455: only ENOENT is the ordinary missing-note case. Any other error
    // (EACCES on a permission flip, ELOOP on a symlink cycle, EIO) is a real
    // fault and must surface, not be masked as NOT_FOUND.
    let realRoot: string;
    let realTarget: string;
    try {
      realRoot = await fs.realpath(vaultRoot);
      realTarget = await fs.realpath(filePath);
    } catch (e: unknown) {
      if ((e as NodeJS.ErrnoException).code === "ENOENT") {
        return { error: "NOT_FOUND", message: `Note not found: ${args.id}` } satisfies ToolError;
      }
      return normalizeError(e, "INGEST_ERROR");
    }
    if (realTarget !== realRoot && !realTarget.startsWith(realRoot + path.sep)) {
      return {
        error: "PATH_TRAVERSAL",
        message: "Note path resolves outside the vault (symlink?)",
      } satisfies ToolError;
    }
    // git's and schist's own directories hold configuration and credentials,
    // not notes: a symlink must not lead a note path into them.
    const reserved = path.relative(realRoot, realTarget).split(path.sep)
      .some((segment) => [".git", ".schist"].includes(segment.toLowerCase()));
    if (reserved) {
      return {
        error: "PATH_TRAVERSAL",
        message: "Note path resolves into .git or .schist (symlink?)",
      } satisfies ToolError;
    }

    let content: string;
    try {
      content = await readNoteText(realTarget);
    } catch (e: unknown) {
      if ((e as NodeJS.ErrnoException).code === "ENOENT") {
        return { error: "NOT_FOUND", message: `Note not found: ${args.id}` } satisfies ToolError;
      }
      return normalizeError(e, "INGEST_ERROR");
    }

    const { parseNote } = await import("./markdown-parser.js");
    const { metadata, body, connections, connectionsProblem } = parseNote(content);
    const meta = metadata as Record<string, unknown>;
    const warning = connectionsWarning(connectionsProblem);

    const confidence = meta.confidence;
    const fileRef = meta.file_ref;
    return {
      id: args.id,
      title: frontmatterString(meta.title),
      date: frontmatterString(meta.date),
      // Same type guards ingest applies to these fields (#278): a non-string
      // status or tag is dropped, not returned, so the result keeps the types
      // the output schema declares.
      status: typeof meta.status === "string" ? meta.status : null,
      tags: stringEntries(meta.tags),
      concepts: stringEntries(meta.concepts),
      body,
      connections,
      ...(warning !== undefined ? { connections_warning: warning } : {}),
      ...(confidence === "low" || confidence === "medium" || confidence === "high"
        ? { confidence }
        : {}),
      ...(typeof fileRef === "string" && fileRef ? { file_ref: fileRef } : {}),
      // Index-derived, best-effort (#489): the file is the source of truth
      // for this tool, so alias links vanish rather than fail the read when
      // the index is missing or rebuilding.
      ...sqliteReader.tryConceptNoteAliasInfo(vaultRoot, args.id),
    };
  } catch (e: unknown) {
    return normalizeError(e, "INGEST_ERROR");
  }
}

/**
 * Yields each `## Connections` edge line in a note body that ingest would
 * index: the connection rule's edges (scanConnections), nothing when the
 * rule finds a problem, as in ingest. Lines are yielded trimmed. Given a
 * whole file, pass connectionBody(content), ingest's body.
 */
export function* bodyConnectionEdgeLines(
  body: string,
): Generator<{ line: string; type: string; target: string }> {
  const lines = splitConnectionLines(normalizeNewlines(body));
  for (const { index, connection } of scanConnections(lines).edges) {
    yield { line: trimConnectionWs(lines[index]), type: connection.type, target: connection.target };
  }
}

/**
 * #317: validate the connection-type vocabulary for a `## Connections`
 * section embedded in a raw body (i.e. NOT generated from structured
 * `connections`). Exactly the lines ingest would index as edges are the
 * lines checked here (see bodyConnectionEdgeLines).
 *
 * #363: `grandfathered` (`${type}\u0000${target}` keys of the edges the
 * index holds for the note) exempts pre-existing edges from the
 * vocabulary check. A note authored before the vocabulary existed (or via
 * the Python CLI, or a direct git edit) may carry an out-of-vocabulary
 * type; without the exemption, every full-body update_note — even one
 * touching unrelated prose — would hard-fail until that line is fixed.
 * Edges the index does not hold are new and stay hard errors.
 */
function validateBodyConnectionTypes(
  body: string,
  config: VaultConfig,
  grandfathered?: ReadonlySet<string>
): ToolError | null {
  for (const { line, type, target } of bodyConnectionEdgeLines(body)) {
    if (config.connectionTypes.includes(type)) continue;
    if (grandfathered?.has(`${type}\u0000${target}`)) continue; // indexed edge — #363
    return {
      error: "VALIDATION_ERROR",
      message:
        `connection type must be one of: ${config.connectionTypes.join(", ")} ` +
        `(got "${type}" in body line "${line}")`,
    } satisfies ToolError;
  }
  return null;
}

function isConceptNoteId(id: string): boolean {
  return isConceptDirName(id.split("/")[0]);
}

function hasConnectionsSection(body: string): boolean {
  // Same rule as parseConnections and ingest: a `## Connections` shown in a
  // fenced code block, or a near-miss heading, yields no edges and is allowed.
  return hasConnectionsHeading(body);
}

/**
 * Validate a connection target for both write paths (add_connection and
 * create_note's structured-connections loop). One definition so the two sites
 * can't drift — the manual-mirroring burden that let #398's guard land in one
 * place and #408's round-trip gap open in the other (#408). Two checks with
 * distinct messages: the boundary check keeps the precise #398 wording (its
 * set is a strict subset of the round-trip check's SLUG_WS_CHARS, so it fires
 * first for the boundary case). Coerce with String() because args are NOT
 * schema-validated at runtime (index.ts casts unchecked) — a non-string
 * target stringifies WITH its contents when buildConnectionLine interpolates
 * it, so the guard must check exactly that written form. A nullish target is
 * "missing" → treated as empty "", never the literal token "undefined".
 * On success the COERCED string is returned and callers must write THAT, not
 * the raw value — validating one coercion and serializing another re-opens
 * the gap for a stateful toString() (clean on the validation call, payload on
 * the interpolation call). Coerce once, validate it, write it.
 */
function validateConnectionTarget(target: unknown): { error: ToolError } | { target: string } {
  const written = target == null ? "" : String(target);
  if (containsLineBoundary(written)) {
    return {
      error: {
        error: "VALIDATION_ERROR",
        message: "connection target must not contain line-break characters",
      } satisfies ToolError,
    };
  }
  if (!isRoundTrippableTarget(written)) {
    return {
      error: {
        error: "VALIDATION_ERROR",
        message: "connection target must be a non-empty token without whitespace (the connection line could not round-trip through the parser)",
      } satisfies ToolError,
    };
  }
  // A '['-leading target round-trips through CONNECTION_RE but Python ingest
  // explicitly skips bracket references (ingest.py parse_connections), so the
  // write would succeed and commit while the edge is never indexed — the same
  // silent-no-op failure mode as a whitespace target, reached one parser
  // later. Reject at write time; the read-side TS/Python divergence on
  // pre-existing bracket lines is tracked in #415.
  if (written.startsWith("[")) {
    return {
      error: {
        error: "VALIDATION_ERROR",
        message: "connection target must not start with '[' (bracket references are skipped by the indexer, so the edge would never be indexed)",
      } satisfies ToolError,
    };
  }
  return { target: written };
}

export async function create_note(
  vaultRoot: string,
  args: {
    owner: string;
    title: string;
    body: string;
    tags?: string[];
    concepts?: string[];
    status?: string;
    connections?: Array<{ target: string; type: string; context?: string }>;
    directory?: string;
    confidence?: "low" | "medium" | "high";
    file_ref?: string;
  },
  config: VaultConfig
): Promise<unknown> {
  try {
    // Identity gate (#63): validate before any path / config checks so an
    // unauthorized caller can't enumerate vault config via error messages.
    // Reassign to the canonicalized owner so the trimmed form flows to
    // both source_agent and the commit subject (avoids divergence when
    // the caller sends e.g. "atwood ").
    const owner = validateOwner(args.owner);
    const syncDirty = await blockWriteIfSyncDirty(vaultRoot);
    if (syncDirty !== null) return syncDirty;
    if (args.confidence !== undefined && !["low", "medium", "high"].includes(args.confidence)) {
      return {
        error: "VALIDATION_ERROR",
        message: `confidence must be one of: low, medium, high (got "${args.confidence}")`,
      } satisfies ToolError;
    }
    if (args.tags !== undefined) {
      const tagsError = validateTags(args.tags, "tags");
      if (tagsError !== null) return tagsError;
    }
    if (args.concepts !== undefined) {
      const arrayError = validateNonEmptyStringArray(args.concepts, "concepts");
      if (arrayError !== null) return arrayError;
      const unknownError = await unknownConceptsError(vaultRoot, config, normalizeConceptSlugs(args.concepts));
      if (unknownError !== null) return unknownError;
    }
    // #276: the JSON-Schema enum in tool-registry is a client-side hint only;
    // enforce server-side like update_note's frontmatter_patch.status check.
    // Validate the RESOLVED value, not just an explicit arg: on a vault whose
    // custom statuses exclude "draft", the bare default must not slip an
    // out-of-vocabulary status onto disk — fall back to the vault's first
    // configured status instead.
    const status = args.status
      ?? (config.statuses.includes("draft") ? "draft" : config.statuses[0]);
    if (!config.statuses.includes(status)) {
      return {
        error: "VALIDATION_ERROR",
        message: `status must be one of: ${config.statuses.join(", ")} (got "${status}")`,
      } satisfies ToolError;
    }
    // #317: a non-array `connections` (object, string) previously fell
    // through to the for-of below — `{}` threw TypeError (surfaced as a
    // misleading GIT_ERROR) and a string iterated per-character. Shape-check
    // first so both come back as typed validation failures.
    if (args.connections !== undefined && !Array.isArray(args.connections)) {
      return {
        error: "VALIDATION_ERROR",
        message: "connections must be an array of { target, type, context? } objects",
      } satisfies ToolError;
    }
    // #304: connections carry a controlled type vocabulary (vault.yaml
    // connection_types); unchecked strings silently drift the graph taxonomy
    // and a type with whitespace/newlines produces `## Connections` lines
    // CONNECTION_RE can't round-trip.
    for (const conn of args.connections ?? []) {
      if (!config.connectionTypes.includes(conn.type)) {
        return {
          error: "VALIDATION_ERROR",
          message: `connection type must be one of: ${config.connectionTypes.join(", ")} (got "${conn.type}")`,
        } satisfies ToolError;
      }
      // #398 (line boundaries) + #408 (empty/whitespace round-trip): both
      // checks live in validateConnectionTarget so this loop and add_connection
      // can't drift. Reassign the validated coercion so buildNote serializes
      // exactly the string the guard checked (see the helper's contract).
      const validated = validateConnectionTarget(conn.target);
      if ("error" in validated) return validated.error;
      conn.target = validated.target;
      // context is sanitized (not rejected) downstream, but sanitizeContext
      // assumes a string — a JSON number/array context would TypeError inside
      // it and surface as a misleading GIT_ERROR. Same String()-coercion rule
      // as the target (#402: cover every free-text field on the line).
      if (conn.context != null) conn.context = String(conn.context);
    }
    // #317: the #304 loop above only covers STRUCTURED connections. buildNote
    // rewrites the `## Connections` section only when structured connections
    // are passed; with none (or an empty array) a section written literally
    // in `body` reaches disk verbatim and ingest indexes its edges with
    // out-of-vocabulary types. Validate at the same write boundary.
    if (args.connections === undefined || args.connections.length === 0) {
      const bodyConnError = validateBodyConnectionTypes(args.body, config);
      if (bodyConnError !== null) return bodyConnError;
    }
    const directory = args.directory ?? "notes";
    if (directory.includes("..") || path.isAbsolute(directory)) {
      return {
        error: "VALIDATION_ERROR",
        message: "Invalid directory: must be relative and not contain ..",
      } satisfies ToolError;
    }
    // Top-level segment match so callers can pass nested paths like
    // `projects/brain-states-friends` without having to enumerate every
    // subdirectory in schist.yaml. Mirrors the ACL's parent-grants-child
    // rule (see cli/schist/acl.py:_scope_matches). The `..` and absolute-
    // path guard above is what enforces safety; this check is content
    // configuration, not a security boundary.
    const topLevel = directory.split("/")[0];
    if (!config.directories.includes(topLevel)) {
      return {
        error: "VALIDATION_ERROR",
        message: `Directory "${directory}" not configured. Allowed top-level: ${config.directories.join(", ")}`,
      } satisfies ToolError;
    }
    if (isConceptDirName(topLevel)) {
      return {
        error: "VALIDATION_ERROR",
        message:
          'create_note writes document-shaped notes and cannot target "concepts". ' +
          "Use create_concept for stable concept nodes.",
      } satisfies ToolError;
    }

    // NFKC fold before validation/slugify so compatibility digits (fullwidth
    // `２０２６`, Arabic-Indic `٢٠٢٦`) that the user clearly intended as a date
    // prefix can't bypass the date-prefix check below by being stripped as
    // non-ASCII by slugify.
    const normalizedTitle = args.title.normalize("NFKC");

    if (rawSlug(normalizedTitle) === "") {
      return {
        error: "VALIDATION_ERROR",
        message: "Title must contain at least one alphanumeric character",
      } satisfies ToolError;
    }

    const slug = slugify(normalizedTitle);

    // #118: reject titles starting with a YYYY-MM-DD date prefix. The
    // filename builder already prepends the date, so accepting a date-
    // prefixed title silently produces e.g. `2026-05-02-2026-05-02-foo.md`.
    // Match the strict zero-padded form followed by `-` or end-of-slug;
    // looser date-like forms (e.g. `2026/5/2`) are intentionally not
    // covered — they don't produce a doubled-date filename. Allow
    // optional leading hyphens because slugify converts leading whitespace
    // (or a literal leading `-`) into a hyphen that survives `.trim()`.
    if (/^-*\d{4}-\d{2}-\d{2}(-|$)/.test(slug)) {
      return {
        error: "VALIDATION_ERROR",
        message: "Title must not start with a YYYY-MM-DD date prefix — the filename already prefixes the date.",
      } satisfies ToolError;
    }

    const date = today();

    // Guard against same-day same-title collision: append HH-MM-SS suffix when
    // the target path is taken so we never silently overwrite a note or
    // produce a git "nothing to commit" error (#408, CLI sibling #406).
    // The race-safe design has two parts, split across this function and
    // writeNote:
    // - the O_EXCL write in writeNote is the AUTHORITATIVE guard (see its
    //   retry loop below). It closes both the concurrent-create race and the
    //   same-second sequential case the old single-probe design lost.
    // - a DANGLING symlink at the write path is NOT a write-through risk on
    //   the MCP side: withWriteLock's in-lock assertResolvesInside (#323)
    //   lstats the path post-checkout and rejects any symlink with
    //   PATH_TRAVERSAL before writeFile runs. (This differs from the CLI,
    //   whose write path has no such in-lock guard — do NOT delete #323
    //   assuming the pre-probe covers it; the pre-probe is pre-lock and
    //   race-able.) The pre-probe's lstat only lets a stray symlink be
    //   suffixed AROUND (parity with the CLI's lexists) rather than turned
    //   into a hard error.
    // pathTaken is a BEST-EFFORT pre-probe only — it picks a nice filename and
    // lets a stray symlink at a candidate be suffixed around (parity with the
    // CLI's lexists) instead of hard-erroring in-lock. It is NOT the collision
    // guard: the authoritative, race-safe check is writeNote's O_EXCL write
    // below (a pre-lock probe is a TOCTOU — see the retry loop). ENOENT is the
    // only "free" signal; any OTHER lstat error (EACCES, EMFILE, ELOOP) is
    // rethrown rather than mis-read as "path free" (#401's distinguish-error-
    // kinds lesson — a bare catch here silently disabled the guard under fd
    // exhaustion). The rethrow is a ToolError shape so normalizeError passes
    // it through as a typed IO_ERROR carrying the vault-RELATIVE path — a raw
    // Node error here surfaced as GIT_ERROR (nothing git-related failed) with
    // the absolute vault path and a stack in details.
    const pathTaken = async (rel: string): Promise<boolean> => {
      try {
        await fs.lstat(path.join(vaultRoot, rel));
        return true;
      } catch (e) {
        const code = e !== null && typeof e === "object" && "code" in e
          ? (e as { code?: string }).code
          : undefined;
        if (code === "ENOENT") return false;
        throw {
          error: "IO_ERROR",
          message: `cannot probe candidate path "${rel}"${code ? ` (${code})` : ""} — refusing to treat an unreadable path as free`,
          details: { code },
        } satisfies ToolError;
      }
    };
    const timeSuffix = new Date()
      .toISOString()
      .split("T")[1]
      .slice(0, 8)       // HH:MM:SS
      .replace(/:/g, "-"); // colons not safe in filenames on all OSes
    // Candidate filenames in priority order: base, then time-suffixed, then
    // -2, -3, … Single source of the sequence, consumed by the pre-probe and
    // the O_EXCL retry loop so both walk the same names.
    // Generator<string, never>: the compiler enforces the sequence is
    // infinite, so .next().value is string with no cast — a future return
    // path would surface as a type error here instead of an undefined
    // silently laundered through `as string`.
    function* candidatePaths(): Generator<string, never> {
      yield `${directory}/${date}-${slug}.md`;
      yield `${directory}/${date}-${slug}-${timeSuffix}.md`;
      for (let counter = 2; ; counter++) {
        yield `${directory}/${date}-${slug}-${timeSuffix}-${counter}.md`;
      }
    }
    const candidates = candidatePaths();
    // Advance to the first candidate the pre-probe reports free. Resumable:
    // the O_EXCL retry loop calls this again to skip past a name a concurrent
    // writer just took.
    const nextFreeCandidate = async (): Promise<string> => {
      for (;;) {
        const cand = candidates.next().value;
        if (!(await pathTaken(cand))) return cand;
      }
    };
    let relPath = await nextFreeCandidate();

    // #155: intersect with vault.yaml write-grants so we never produce a
    // local commit the hub's pre-receive will reject. Fail-open when
    // vault.yaml is missing or malformed (see loadVaultAcl's comment).
    //
    // PIVOT POINT: if we ever want soft-warn instead of hard-reject
    // (produce the note, attach a warning to the response), flip this
    // early-return into a syncWarning accumulator entry alongside the
    // existing one. One branch to change — keep it that way.
    const acl = loadVaultAcl(vaultRoot);
    if (acl !== null) {
      const scope = deriveScope(relPath);
      const aclIdentity = resolveAclIdentity(owner);
      if (!canWrite(acl, aclIdentity, scope)) {
        return {
          error: "ACL_DENIED",
          message:
            `Identity '${aclIdentity}' is not granted write access to scope ` +
            `'${scope}' by vault.yaml. Hub push would reject this write. ` +
            `Ask the hub admin to extend your write grant.`,
        } satisfies ToolError;
      }
    }

    const metadata: Record<string, unknown> = {
      title: args.title,
      date,
      tags: args.tags !== undefined ? normalizeTags(args.tags) : [],
      // #302: mirror the tags normalization — ingest stores the normalized
      // slug in the index, so writing the raw value to disk makes the file
      // and the DB disagree on the concept identifier.
      concepts: args.concepts !== undefined ? normalizeConceptSlugs(args.concepts) : [],
      status,
      source_agent: owner,
    };
    if (args.confidence !== undefined) {
      metadata.confidence = args.confidence;
    }
    if (typeof args.file_ref === "string" && args.file_ref) {
      metadata.file_ref = args.file_ref;
    }

    const noteContent = buildNote(metadata, args.body, args.connections);
    // O_EXCL write with EEXIST-retry: the ONLY race-safe collision guard
    // (#408). The pre-probe above chose relPath, but between that probe and
    // the write a concurrent create_note (the "vault push burst" pattern) can
    // take the same name — writeNote's exclusive flag makes that loser's write
    // throw EEXIST INSIDE the mutex, so we advance to the next free candidate
    // and retry instead of truncating the winner's note. The counter is
    // unbounded in principle; MAX_COLLISION_RETRIES caps the pathological case
    // (every candidate racing) so a wedged filesystem can't spin forever.
    const MAX_COLLISION_RETRIES = 50;
    let result: Awaited<ReturnType<typeof writeNote>> | undefined;
    for (let attempt = 0; ; attempt++) {
      try {
        result = await writeNote(vaultRoot, relPath, noteContent, args.title, owner, { exclusive: true });
        break;
      } catch (e) {
        // A filename collision is EEXIST from the exclusive OPEN specifically.
        // withWriteLock's mkdir(dirname, {recursive}) also throws EEXIST when
        // the parent dir exists as a FILE on the write branch (branch-skew) —
        // syscall-blind retrying would misread that as a collision and burn a
        // full checkout cycle per candidate before failing anyway.
        const err = e !== null && typeof e === "object" ? (e as { code?: string; syscall?: string }) : {};
        const isCollision = err.code === "EEXIST" && err.syscall === "open";
        if (!isCollision) throw e;
        if (attempt >= MAX_COLLISION_RETRIES) {
          // Typed instead of rethrowing the raw EEXIST: the outer catch's
          // normalizeError fallback is GIT_ERROR (nothing git-related failed)
          // and the raw Node message carries the absolute vault path.
          return {
            error: "COLLISION_RETRIES_EXHAUSTED",
            message: `could not find a free filename for "${directory}/${date}-${slug}*.md" after ${MAX_COLLISION_RETRIES} collision retries — extreme concurrent create_note contention on this title; retry, or vary the title`,
          } satisfies ToolError;
        }
        relPath = await nextFreeCandidate();
      }
    }

    // Always-fire even on dedup'd writes: triggerSpokePush is the SOLE spoke→hub
    // mechanism (no git hook handles it), so gating it on `committed` would
    // silently strand any catch-up push for previously-failed sync attempts.
    // triggerIngestion follows suit for symmetry; cost is negligible and the
    // alternative (stale SQLite if an external editor mutated the vault between
    // commits) is worse than a redundant spawn.
    triggerIngestion(vaultRoot);
    triggerSpokePush(vaultRoot);

    // Surface any pending sync-failure sentinel. Typically catches PRIOR
    // pushes (this call's push is fire-and-forget and usually still in
    // flight), but a fast-failing spawn (e.g. ENOENT on schist binary) can
    // synchronously enqueue child.on("error") soon enough that THIS call's
    // failure is included too — either case is a real signal the agent
    // should see, so we don't try to distinguish.
    const syncWarning = await readSyncWarning(vaultRoot);
    const createdWarning = connectionsWarning(connectionsProblemOf(scanNoteConnections(noteContent).scan));
    return {
      id: relPath,
      path: relPath,
      commitSha: result.commitSha,
      ...(result.commitWarning ? { commitWarning: result.commitWarning } : {}),
      ...(syncWarning !== undefined ? { syncWarning } : {}),
      ...(createdWarning !== undefined ? { connectionsWarning: createdWarning } : {}),
    };
  } catch (e: unknown) {
    return normalizeError(e, "GIT_ERROR");
  }
}

/**
 * Create a stable concept node under <concept dir>/<slug>.md.
 *
 * Concepts are a distinct node type, not document notes in a special folder:
 * they have a caller-chosen stable slug and omit date/status/concepts,
 * confidence, file_ref, and outgoing Connections sections. Legacy
 * document-shaped files already under concepts/ remain readable; this writer
 * only prevents minting more of them. Issue #454.
 */
export async function create_concept(
  vaultRoot: string,
  args: {
    owner: string;
    slug: string;
    title: string;
    body: string;
    tags?: string[];
  },
  config: VaultConfig
): Promise<unknown> {
  try {
    const owner = validateOwner(args.owner);
    const syncDirty = await blockWriteIfSyncDirty(vaultRoot);
    if (syncDirty !== null) return syncDirty;

    // The concept axis is matched without regard to case (isConceptDirName) and
    // the note is written under the configured spelling (#939, #932).
    const conceptDir = config.directories.find((d) => isConceptDirName(d));
    if (conceptDir === undefined) {
      return {
        error: "VALIDATION_ERROR",
        message: 'Concept creation is disabled because "concepts" is not a configured directory.',
      } satisfies ToolError;
    }
    // Reject degenerate hyphen slugs (`-`, `--`, `-foo`, `foo-`) that the
    // permissive `[a-z0-9-]+` accepted but create_note's slugify never emits:
    // require alphanumeric words joined by single interior hyphens.
    if (typeof args.slug !== "string" || !/^[a-z0-9]+(-[a-z0-9]+)*$/.test(args.slug)) {
      return {
        error: "VALIDATION_ERROR",
        message:
          "slug must be lowercase alphanumeric words joined by single hyphens " +
          "(pattern [a-z0-9]+(-[a-z0-9]+)*): no leading, trailing, or repeated hyphens",
      } satisfies ToolError;
    }
    // Cap before the filename hits the filesystem: an over-long slug otherwise
    // throws ENAMETOOLONG inside writeNote, which normalizeError mislabels as a
    // GIT_ERROR (nothing git failed) leaking the absolute vault path. NAME_MAX
    // is 255 bytes on ext4/APFS; 200 leaves headroom for the `.md` stem and
    // shorter limits on other filesystems.
    if (args.slug.length > 200) {
      return {
        error: "VALIDATION_ERROR",
        message: `slug must be at most 200 characters (got ${args.slug.length})`,
      } satisfies ToolError;
    }
    if (typeof args.title !== "string" || !args.title.trim()) {
      return {
        error: "VALIDATION_ERROR",
        message: "title must be a non-empty string",
      } satisfies ToolError;
    }
    if (typeof args.body !== "string") {
      return {
        error: "VALIDATION_ERROR",
        message: "body must be a string",
      } satisfies ToolError;
    }
    if (args.tags !== undefined) {
      const tagsError = validateTags(args.tags, "tags");
      if (tagsError !== null) return tagsError;
    }
    if (hasConnectionsSection(args.body)) {
      return {
        error: "VALIDATION_ERROR",
        message: "Concept nodes cannot contain an outgoing ## Connections section.",
      } satisfies ToolError;
    }

    const relPath = `${conceptDir}/${args.slug}.md`;
    const acl = loadVaultAcl(vaultRoot);
    if (acl !== null) {
      const scope = deriveScope(relPath);
      const aclIdentity = resolveAclIdentity(owner);
      if (!canWrite(acl, aclIdentity, scope)) {
        return {
          error: "ACL_DENIED",
          message:
            `Identity '${aclIdentity}' is not granted write access to scope ` +
            `'${scope}' by vault.yaml. Hub push would reject this write. ` +
            `Ask the hub admin to extend your write grant.`,
        } satisfies ToolError;
      }
    }

    const metadata: Record<string, unknown> = {
      title: args.title,
      tags: args.tags !== undefined ? normalizeTags(args.tags) : [],
      source_agent: owner,
    };
    const content = buildNote(metadata, args.body);

    let result: Awaited<ReturnType<typeof writeNote>>;
    try {
      result = await writeNote(vaultRoot, relPath, content, args.title, owner, { exclusive: true });
    } catch (e: unknown) {
      const err = e !== null && typeof e === "object"
        ? (e as { code?: string; syscall?: string })
        : {};
      if (err.code === "EEXIST" && err.syscall === "open") {
        return {
          error: "VALIDATION_ERROR",
          message: `Concept already exists: ${relPath}`,
        } satisfies ToolError;
      }
      throw e;
    }

    triggerIngestion(vaultRoot);
    triggerSpokePush(vaultRoot);

    const syncWarning = await readSyncWarning(vaultRoot);
    return {
      id: relPath,
      path: relPath,
      commitSha: result.commitSha,
      ...(result.commitWarning ? { commitWarning: result.commitWarning } : {}),
      ...(syncWarning !== undefined ? { syncWarning } : {}),
    };
  } catch (e: unknown) {
    return normalizeError(e, "GIT_ERROR");
  }
}

export async function add_connection(
  vaultRoot: string,
  args: { owner: string; source: string; target: string; type: string; context?: string },
  config: VaultConfig
): Promise<unknown> {
  try {
    // Identity gate (#63): same ordering as create_note. Reassign to the
    // canonicalized owner for downstream stamps.
    const owner = validateOwner(args.owner);
    const syncDirty = await blockWriteIfSyncDirty(vaultRoot);
    if (syncDirty !== null) return syncDirty;
    // #304: same controlled-vocabulary check as create_note's connections.
    if (!config.connectionTypes.includes(args.type)) {
      return {
        error: "VALIDATION_ERROR",
        message: `connection type must be one of: ${config.connectionTypes.join(", ")} (got "${args.type}")`,
      } satisfies ToolError;
    }
    // #398 (line boundaries) + #408 (empty/whitespace round-trip): a forged
    // multi-line target would index an extra edge only the SOURCE write was
    // ACL-gated for; an empty/whitespace target writes a line that never
    // round-trips. Shared with create_note via validateConnectionTarget so
    // the two sites can't drift. Ordering note: this VALIDATION_ERROR fires
    // before the ACL check below — a malformed request is rejected on its
    // own merits and we don't disclose grant state for input that could
    // never have produced an edge.
    const validatedTarget = validateConnectionTarget(args.target);
    if ("error" in validatedTarget) return validatedTarget.error;
    // Write (and echo back) the validated coercion, never the raw value —
    // see validateConnectionTarget's coerce-once contract.
    args.target = validatedTarget.target;
    // Same String()-coercion for context as create_note's structured loop:
    // sanitizeContext assumes a string and a non-string context would
    // TypeError into a misleading GIT_ERROR.
    if (args.context != null) args.context = String(args.context);
    const srcIdError = validateNoteId(args.source, config);
    if (srcIdError !== null) return srcIdError;
    if (isConceptNoteId(args.source)) {
      return {
        error: "VALIDATION_ERROR",
        message: "Concept nodes cannot be connection sources; connections point to concepts.",
      } satisfies ToolError;
    }
    const filePath = path.join(vaultRoot, args.source);
    const absVaultRoot = path.resolve(vaultRoot);
    const absFilePath = path.resolve(filePath);
    if (!absFilePath.startsWith(absVaultRoot + path.sep)) {
      return { error: "PATH_TRAVERSAL", message: "Source path is outside vault root" } satisfies ToolError;
    }
    if (!(await resolvesInsideVault(vaultRoot, args.source))) {
      return { error: "PATH_TRAVERSAL", message: "Source path resolves outside the vault (symlink?)" } satisfies ToolError;
    }

    let content: string;
    try {
      content = await readNoteText(filePath);
    } catch (e: unknown) {
      if (e instanceof NoteDecodeError) return normalizeError(e);
      return { error: "NOT_FOUND", message: `Source note not found: ${args.source}` } satisfies ToolError;
    }

    // #155: ACL check — mirror create_note's guard. args.source is the
    // vault-relative path; scope derivation uses the same rule as
    // pre_receive.py:derive_scope on the hub.
    const acl = loadVaultAcl(vaultRoot);
    if (acl !== null) {
      const scope = deriveScope(args.source);
      const aclIdentity = resolveAclIdentity(owner);
      if (!canWrite(acl, aclIdentity, scope)) {
        return {
          error: "ACL_DENIED",
          message:
            `Identity '${aclIdentity}' is not granted write access to scope ` +
            `'${scope}' by vault.yaml. Hub push would reject this write. ` +
            `Ask the hub admin to extend your write grant.`,
        } satisfies ToolError;
      }
    }

    const conn = { target: args.target, type: args.type, context: args.context };
    const connLine = buildConnectionLine(conn);

    // Line-scan insert shared with the CLI's append_connection (parity pinned
    // by schema/connection-append-parity.json). The former regex here anchored
    // on a bare `## Connections\n`, so a CRLF note silently dropped the edge
    // while reporting success (#366) — see insertConnectionLine's contract.
    // Re-read and insert inside the vault lock (#724): the pre-lock read above
    // is only for NOT_FOUND and the ACL gate, so a concurrent write to the same
    // note cannot be overwritten with a stale copy.
    const result = await rewriteNote(
      vaultRoot,
      args.source,
      `connection ${args.type} → ${args.target} on ${args.source}`,
      owner,
      (current) => insertConnectionLine(current, connLine),
    );

    triggerIngestion(vaultRoot);
    triggerSpokePush(vaultRoot);

    // Surface pending sync-failure sentinel — see create_note for the
    // capture-timing notes.
    const syncWarning = await readSyncWarning(vaultRoot);
    return {
      source: args.source,
      target: args.target,
      type: args.type,
      commitSha: result.commitSha,
      ...(result.commitWarning ? { commitWarning: result.commitWarning } : {}),
      ...(syncWarning !== undefined ? { syncWarning } : {}),
    };
  } catch (e: unknown) {
    return normalizeError(e, "GIT_ERROR");
  }
}

/**
 * Tokens a `## Connections` line might use to reference the note `id`. Always
 * the full vault path; for a concept note (`concepts/<slug>.md`, or the
 * casefold axis `Concepts/<slug>.md`) also the bare slug, because edges to
 * concepts are stored either way (see sqlite-reader's conceptEdgeJoinCondition).
 * Without this, deleting a concept note would miss inbound edges written as the
 * bare slug. The bare slug goes only to a note that is the sole claimant of
 * the slug (soleConceptClaimant): while another file claims it, a bare
 * reference still resolves after the delete, so stripping it would lose a
 * valid reference.
 */
async function noteRefTokens(vaultRoot: string, id: string, dirs: string[]): Promise<string[]> {
  const tokens = new Set<string>([id]);
  const m = id.match(/^concepts\/(.+)\.md$/i);
  if (m) {
    const stem = path.posix.basename(m[1]);
    const slug = normalizeConceptSlug(stem);
    if (await soleConceptClaimant(vaultRoot, id, slug, dirs)) {
      tokens.add(m[1]);
      // Ingest stores the concept slug normalized (lowercase).
      tokens.add(slug);
    }
  }
  return [...tokens];
}

/** A concept-axis .md entry; regular is false for a symlink or other non-regular file. */
interface ConceptAxisFile { rel: string; regular: boolean }

/**
 * Indexed-scope Markdown files that could declare a concept.
 * A Markdown symlink or other non-regular Markdown entry is never opened.
 * Directory symlinks and non-Markdown assets are outside the ingest walk.
 */
async function conceptFiles(vaultRoot: string, dirs: string[]): Promise<ConceptAxisFile[]> {
  const out: ConceptAxisFile[] = [];
  const walk = async (rel: string): Promise<void> => {
    for (const entry of await fs.readdir(path.join(vaultRoot, rel), { withFileTypes: true })) {
      const child = `${rel}/${entry.name}`;
      if ([".git", ".schist"].includes(entry.name) || entry.name.toLowerCase() === "readme.md") continue;
      if (entry.isDirectory()) await walk(child);
      else if (entry.name.endsWith(".md")) out.push({ rel: child, regular: entry.isFile() });
    }
  };
  const roots = new Set(dirs.map(dir => dir.split("/")[0].toLowerCase()));
  roots.add("concepts");
  const support = new Set(["readme.md", "schema.md", "tags.md", "conventions.md"]);
  for (const entry of await fs.readdir(vaultRoot, { withFileTypes: true })) {
    if (roots.has(entry.name.toLowerCase()) && entry.isDirectory()) await walk(entry.name);
    else if (entry.name.endsWith(".md") && !support.has(entry.name.toLowerCase())) {
      out.push({ rel: entry.name, regular: entry.isFile() });
    }
  }
  return out;
}

// Enough for any real frontmatter block; a note is not read past this.
const CLAIMANT_HEAD_BYTES = 64 * 1024;

// The standalone word `concept`: not inside a longer bare word or key
// (`conceptual`, `concepts`, `AI-concept`, `concept-x`). The lookbehind and
// lookahead are single characters, so the match is linear.
const TOML_CONCEPT_WORD = /(?<![A-Za-z0-9_-])concept(?![A-Za-z0-9_-])/i;

/**
 * Whether a line of a TOML frontmatter block could set the top-level `concept`
 * key, so the file may claim a concept slug. Ingest now reads the block with
 * tomllib; older ingest environments used python-frontmatter's `toml`
 * handler, which is not a conforming TOML reader: it stored a dotted key that ends in `concept` and has a multi-line value at
 * the top level (`x.concept = """a` newline `b"""` gives `{"x": {}, "concept":
 * "a\nb"}`), and it accepts an empty first key part (`.concept = 1`,
 * `"".concept = 1`). A scanner that looks only at the first key part misses
 * both, so the rule over-matches (a false claimant only leaves a stale
 * reference; a missed one would strip a reference that still resolves):
 *   - a table or array-of-tables header (first character `[`): claims when its
 *     first part is `concept`, bare or quoted (`[concept]`, `[[ "concept" . a ]]`);
 *     `[tool.concept]` does not;
 *   - any other line: claims when it contains the standalone word `concept`
 *     anywhere (`concept = 1`, `x.concept = """a`, `"concept" = 1`,
 *     `.concept = 1`), unless its first character is `#` (a comment). A longer
 *     word (`conceptual`, `concepts`, `AI-concept`, `concept-x`) does not claim;
 *   - a line that starts with a double-quoted key part holding a backslash
 *     escape claims, since an escape can spell `concept` (a unicode escape for
 *     "e") without containing it.
 * Whitespace is Python's (PY_WHITESPACE: it has U+0085 and U+001C-U+001F, which
 * JS `\s` lacks). Case is ignored although TOML keys are case-sensitive. The
 * scan is a single pass, so the cost is linear in the line however it is
 * padded.
 */
export function tomlLineMayClaimConcept(line: string): boolean {
  const n = line.length;
  const skipWs = (from: number): number => {
    let i = from;
    while (i < n && PY_WHITESPACE.includes(line[i])) i++;
    return i;
  };
  let i = skipWs(0);
  const header = line[i] === "[";
  if (header) {
    i++;
    if (line[i] === "[") i++;
    i = skipWs(i);
  }
  // The first key part, if quoted: a backslash before its end claims.
  let part: string | null = null;
  if (line[i] === '"' || line[i] === "'") {
    const quote = line[i];
    let j = i + 1;
    while (j < n && line[j] !== quote) {
      if (quote === '"' && line[j] === "\\") return true;
      j++;
    }
    if (j < n) {
      part = line.slice(i + 1, j);
      i = j + 1;
    }
  }
  if (!header) {
    return line[skipWs(0)] !== "#" && TOML_CONCEPT_WORD.test(line);
  }
  if (part === null) {
    if (line[i] === '"' || line[i] === "'") return false; // unterminated quote: no key part
    let j = i;
    while (j < n && /[A-Za-z0-9_-]/.test(line[j])) j++;
    part = line.slice(i, j);
    i = j;
  }
  if (part.toLowerCase() !== "concept") return false;
  i = skipWs(i);
  return i >= n || line[i] === "]" || line[i] === ".";
}

/**
 * The `concept:` key of a regular file inside the vault, from its first
 * CLAIMANT_HEAD_BYTES bytes. Throws when the file cannot be read as a regular
 * file, or when it is longer than the head and the head does not hold a whole
 * frontmatter block. A `concept:` that is not a string falls back to the stem
 * of `stemPath` (ingest uses the stem of the indexed path, which for a symlink
 * is the link's, not the target's).
 */
async function readConceptKey(vaultRoot: string, rel: string, stemPath: string = rel): Promise<string | null> {
  if (!(await resolvesInsideVault(vaultRoot, rel))) throw new Error("outside the vault");
  const handle = await fs.open(
    path.join(vaultRoot, rel),
    fsConstants.O_RDONLY | fsConstants.O_NOFOLLOW | fsConstants.O_NONBLOCK,
  );
  try {
    const st = await handle.stat();
    if (!st.isFile()) throw new Error("not a regular file");
    const buf = Buffer.alloc(Math.min(st.size, CLAIMANT_HEAD_BYTES));
    const { bytesRead } = await handle.read(buf, 0, buf.length, 0);
    if (bytesRead !== buf.length) throw new Error("incomplete concept header");
    const bytes = buf.subarray(0, bytesRead);
    const truncated = st.size > CLAIMANT_HEAD_BYTES;
    // A cut head may end inside a character, so it is decoded leniently; a
    // whole file is decoded as ingest does.
    const text = truncated
      ? normalizeNewlines(new TextDecoder("utf-8").decode(bytes))
      : decodeNoteBytes(bytes, path.basename(rel));
    if (truncated && frontmatterLength(text) === 0) throw new Error("frontmatter not within the head");
    // Read ingest's frontmatter slice: five-dash and indented starts may
    // place a concept key in metadata even when the writer sees body text.
    const length = frontmatterLength(text);
    if (!length) {
      if (hasNonYamlOpener(text)) throw new Error("unrecognized frontmatter");
      return null;
    }
    const header = text.slice(0, length).trim();
    const lines = header.split("\n");
    let metadata: unknown;
    if (/^-{3,}$/.test(lines[0].trim())) metadata = yamlLoad(lines.slice(1, -1).join("\n"));
    else if (lines[0].trim() === "{") metadata = JSON.parse(header);
    else if (/^\+{3,}$/.test(lines[0].trim())) {
      // Ingest reads a TOML block with tomllib, and older ingest environments
      // only when the `toml` package was installed. A block with no line that could
      // set the top-level `concept` key claims nothing either way; any line
      // that could (see tomlLineMayClaimConcept) keeps the throw so the file counts
      // as a claimant. The word in a value, a comment or a longer key does not.
      if (lines.slice(1, -1).some(tomlLineMayClaimConcept)) throw new Error("unrecognized frontmatter");
      return null;
    }
    else throw new Error("unrecognized frontmatter");
    if (!metadata || typeof metadata !== "object" || !("concept" in metadata)) return null;
    return typeof metadata.concept === "string" ? normalizeConceptSlug(metadata.concept)
      : normalizeConceptSlug(path.posix.basename(stemPath, ".md"));
  } finally {
    await handle.close();
  }
}

/**
 * #940: a note's `concepts` must name concepts that exist. A slug the index
 * does not hold would otherwise be committed and then minted as a stub concept
 * node by the next ingest, so a misspelling shows up as a real concept. Refuses
 * the slugs (already normalized) that neither the index nor a concept file under
 * the concept directory (the index can lag a just-created concept) knows, except
 * those in `present`, which the note already carries. Allows everything when the
 * index cannot be read, so writes stay possible before the first ingest.
 */
async function unknownConceptsError(
  vaultRoot: string,
  config: VaultConfig,
  slugs: string[],
  present: ReadonlySet<string> = new Set(),
): Promise<ToolError | null> {
  const candidates = [...new Set(slugs)].filter((slug) => !present.has(slug));
  if (candidates.length === 0) return null;
  const known = sqliteReader.tryKnownConceptSlugs(vaultRoot, candidates);
  if (known === null) return null;
  let unknown = candidates.filter((slug) => !known.has(slug));
  if (unknown.length === 0) return null;
  try {
    const stems = new Set(
      (await conceptFiles(vaultRoot, config.directories))
        .filter(({ rel }) => isConceptDirName(rel.split("/")[0]))
        .map(({ rel }) => normalizeConceptSlug(path.posix.basename(rel, ".md"))),
    );
    unknown = unknown.filter((slug) => !stems.has(slug));
  } catch {
    // A tree that cannot be listed leaves the index's answer as it is.
  }
  if (unknown.length === 0) return null;
  return {
    error: "VALIDATION_ERROR",
    message:
      `unknown concept slugs: ${unknown.map((slug) => JSON.stringify(slug)).join(", ")}. ` +
      "Find an existing slug with list_concepts, or create the concept with create_concept first.",
  };
}

/**
 * Whether `id` is the only file that claims the normalized concept slug. A
 * claimant is any file under a concepts directory (any case, any depth) whose
 * filename stem, or whose `concept:` frontmatter key (the key ingest reads),
 * normalizes to the slug. The claimant check reads only regular files inside
 * the vault. A symlink is never opened: one that dangles or resolves outside
 * the vault (ingest skips those) claims nothing, one that resolves to a file
 * inside the vault claims through that file's `concept:` key, and one under a
 * concepts directory named for the slug counts as a claimant wherever it
 * points. A file whose frontmatter cannot be read counts as a claimant. False when the
 * tree cannot be listed or `id` itself declares a different slug. This
 * deliberately does not reproduce ingest's ranking of claimants: when in doubt
 * the answer is false, because leaving a stale reference is acceptable and
 * stripping one that still resolves is not. A document outside the concepts
 * axis can also claim the slug through its frontmatter.
 */
async function soleConceptClaimant(vaultRoot: string, id: string, slug: string, dirs: string[]): Promise<boolean> {
  let files: ConceptAxisFile[];
  try {
    files = await conceptFiles(vaultRoot, dirs);
  } catch {
    return false;
  }
  let realRoot: string | null = null;
  for (const { rel, regular } of files) {
    let keyPath = rel;
    if (!regular) {
      // A link under a concepts directory whose name is the slug may be what
      // ingest resolves the slug to, wherever it points: a claimant.
      if (isConceptStemClaim(rel, slug)) return false;
      // Otherwise follow ingest: it skips a link that dangles, loops, or
      // resolves outside the vault or into .git/.schist, and indexes one that
      // resolves inside with its target's content. Only the resolved path of
      // an in-vault target is ever opened, never the link.
      try {
        realRoot ??= await fs.realpath(vaultRoot);
        const target = await fs.realpath(path.join(vaultRoot, rel));
        const inside = path.relative(realRoot, target);
        // `..arch` is a directory name, not a step out of the vault.
        if (inside === "" || inside === ".." || inside.startsWith(".." + path.sep) || path.isAbsolute(inside)) continue;
        const parts = inside.split(path.sep);
        if (parts.includes(".git") || parts.includes(".schist")) continue;
        keyPath = parts.join("/");
        // A link to the note being deleted only aliases it.
        if (keyPath === id) continue;
        // ingest cannot read a directory and skips it.
        if ((await fs.stat(path.join(realRoot, keyPath))).isDirectory()) continue;
      } catch (e) {
        // Only what ingest skips (dangling, loop, a file in the path): anything
        // else (EACCES, EIO, ESTALE, EMFILE) keeps the conservative answer.
        if (["ENOENT", "ELOOP", "ENOTDIR"].includes((e as NodeJS.ErrnoException).code ?? "")) continue;
        return false;
      }
    }
    let declared: string | null;
    try {
      declared = await readConceptKey(vaultRoot, keyPath, rel);
    } catch {
      return false;
    }
    // The note's own key decides its slug; one that differs from the stem
    // means the stem-derived slug is not this note's.
    if (rel === id) {
      if (declared !== null && declared !== slug) return false;
      continue;
    }
    if (isConceptStemClaim(rel, slug) || declared === slug) return false;
  }
  return true;
}

/** Whether `rel` sits under a concepts directory and its filename stem normalizes to `slug`. */
function isConceptStemClaim(rel: string, slug: string): boolean {
  return rel.split("/")[0].toLowerCase() === "concepts" && normalizeConceptSlug(path.posix.basename(rel, ".md")) === slug;
}

// Explicit whitespace set shared verbatim with cli/schist/ingest.py's
// _normalize_concept_slug — the UNION of both engines' \s sets, so either
// language's notion of whitespace becomes a slug separator (#303/#318).
// Single-sourced in markdown-parser.ts since #338 extended it to title
// slugs and connection lines. schema/concept-slug-parity.json pins both
// implementations to the same table.
const SLUG_WS_SET = new Set(SLUG_WS_CHARS);
// None of the members are regex metacharacters, so they can sit in a class raw.
const SLUG_WS_RUN = new RegExp(`[${SLUG_WS_CHARS}]+`, "g");

/**
 * Edge-strip via index scan — LINEAR — not a `^[ws]+|[ws]+$` regex, which
 * backtracks quadratically over interior whitespace runs (~6s on a
 * 100k-space string; `concepts` args reach this with no length validation,
 * and the server is single-threaded).
 */
function trimSlugWs(value: string): string {
  let start = 0;
  let end = value.length;
  while (start < end && SLUG_WS_SET.has(value[start])) start++;
  while (end > start && SLUG_WS_SET.has(value[end - 1])) end--;
  return start === 0 && end === value.length ? value : value.slice(start, end);
}

/**
 * Normalize every concept slug and drop repeats, keeping first-occurrence
 * order. Two spellings of one concept ("ML", "ml") must be written once:
 * ingest adds one `references` edge per list entry.
 */
function normalizeConceptSlugs(values: string[]): string[] {
  return [...new Set(values.map(normalizeConceptSlug))];
}

/** @internal — exported for the schema/concept-slug-parity.json fixture test. */
export function normalizeConceptSlug(value: string): string {
  return trimSlugWs(value).toLowerCase().replace(SLUG_WS_RUN, "-");
}

/**
 * Remove every edge line of `content`'s `## Connections` section whose
 * target matches any of `targets`. Returns the rewritten content and the
 * count removed. Used by delete_note's cascade path to repair notes that
 * linked to a deleted note. The lines removed are exactly the edges the
 * connection rule reads (scanNoteConnections, ingest's rule): a note the
 * rule indexes nothing from is left alone. A section left with no
 * non-blank line is removed with its heading.
 *
 * The result is checked: it must read as the note's edges minus the removed
 * ones, or ConnectionWriteError is thrown and the repair is not written.
 * Output is "\n"-joined with a single trailing newline (CRLF and CR become
 * LF), insertConnectionLine's contract.
 */
export function stripConnectionsTo(content: string, targets: string[]): { content: string; removed: number } {
  const targetSet = new Set(targets);
  const { lines, scan } = scanNoteConnections(content);
  const drop = new Set(scan.edges.filter((e) => targetSet.has(e.connection.target)).map((e) => e.index));
  if (drop.size === 0) return { content, removed: 0 };
  const kept = scan.edges.filter((e) => !drop.has(e.index)).map((e) => e.connection);
  let out = lines.filter((_l, i) => !drop.has(i));
  const heading = scan.heading;
  const end = scan.end - drop.size;
  if (out.slice(heading + 1, end).every(isBlank)) {
    // Nothing left in the section: drop it, keeping one blank line as the
    // separator before what follows (or the file's trailing newline, #280).
    const before = out.slice(0, heading);
    while (before.length > 0 && isBlank(before[before.length - 1])) before.pop();
    out = [...before, "", ...out.slice(end)];
  }
  let text = out.join("\n");
  if (text !== "" && !text.endsWith("\n")) text += "\n";
  verifyNoteConnections(text, kept, "removing connections to the deleted note");
  return { content: text, removed: drop.size };
}

/**
 * Remove any of `targets` from a note's `concepts:` frontmatter list. Edges to
 * a concept are created by ingest BOTH from `## Connections` lines AND from the
 * bare slug in another note's `concepts:` frontmatter (ingest.py inserts a
 * `references` edge per frontmatter concept). delete_note's cascade strips the
 * body lines via stripConnectionsTo; without this, the frontmatter reference
 * survives and the very next ingest recreates the deleted concept as a
 * placeholder plus a dangling edge — so cascade-deleting a concept wouldn't
 * stick. Returns the rewritten content and whether anything changed. #119.
 */
function stripConceptRefs(content: string, targets: string[]): { content: string; changed: boolean } {
  // Ingest reads no frontmatter from this note, so it holds no concept
  // references to remove, whatever gray-matter reads.
  if (frontmatterLength(normalizeNewlines(content)) === 0) return { content, changed: false };
  const { metadata, body } = parseNoteForRewrite(content, "removing the concept from the note's frontmatter");
  const concepts = metadata.concepts;
  if (!Array.isArray(concepts)) return { content, changed: false };
  const targetSet = new Set(targets.flatMap((target) => [target, normalizeConceptSlug(target)]));
  const filtered = concepts.filter((c) => typeof c !== "string" || !targetSet.has(normalizeConceptSlug(c)));
  if (filtered.length === concepts.length) return { content, changed: false };
  const newMeta: Record<string, unknown> = { ...metadata, concepts: filtered };
  // Same Date-coercion guard as update_note: don't let the round-trip rewrite
  // an untouched `date:` into a full ISO timestamp.
  for (const [key, value] of Object.entries(newMeta)) {
    if (value instanceof Date) newMeta[key] = value.toISOString().split("T")[0];
  }
  const out = buildNote(newMeta, body);
  verifyNoteConnections(
    out,
    scanNoteConnections(content).scan.edges.map((e) => e.connection),
    "removing the concept from the note's frontmatter",
  );
  return { content: out, changed: true };
}

/**
 * delete_note tool handler (#119). Removes a note via `git rm`.
 *
 * Inbound-edge safety: by default, refuses with INBOUND_EDGES if other notes
 * link to this one (listing them so the caller can clean up first). Pass
 * cascade=true to delete anyway AND strip the now-dangling `## Connections`
 * lines from those linking notes in the same commit.
 *
 * Mirrors create_note/add_connection ordering: identity gate → sync-dirty gate
 * → path-traversal guard → existence → ACL → mutate → trigger ingest + push.
 */
export async function delete_note(
  vaultRoot: string,
  args: { owner: string; id: string; cascade?: boolean },
  config: VaultConfig
): Promise<unknown> {
  try {
    const owner = validateOwner(args.owner);
    const syncDirty = await blockWriteIfSyncDirty(vaultRoot);
    if (syncDirty !== null) return syncDirty;

    const idError = validateNoteId(args.id, config);
    if (idError !== null) return idError;

    const filePath = path.join(vaultRoot, args.id);
    const absVaultRoot = path.resolve(vaultRoot);
    const absFilePath = path.resolve(filePath);
    if (!absFilePath.startsWith(absVaultRoot + path.sep)) {
      return { error: "PATH_TRAVERSAL", message: "Note path is outside vault root" } satisfies ToolError;
    }

    try {
      await fs.access(filePath);
    } catch {
      return { error: "NOT_FOUND", message: `Note not found: ${args.id}` } satisfies ToolError;
    }

    // Resolve symlinks (see resolvesInsideVault): a tracked symlink at args.id
    // pointing outside the vault would otherwise let `git rm` operate out of
    // tree. The lexical guard above is string-only. #119.
    if (!(await resolvesInsideVault(vaultRoot, args.id))) {
      return { error: "PATH_TRAVERSAL", message: "Note path resolves outside the vault (symlink?)" } satisfies ToolError;
    }

    // ACL — mirror create_note/add_connection. args.id is the vault-relative
    // path; same scope derivation the hub's pre_receive uses.
    const acl = loadVaultAcl(vaultRoot);
    const aclIdentity = acl !== null ? resolveAclIdentity(owner) : "";
    if (acl !== null) {
      const scope = deriveScope(args.id);
      if (!canWrite(acl, aclIdentity, scope)) {
        return {
          error: "ACL_DENIED",
          message:
            `Identity '${aclIdentity}' is not granted write access to scope ` +
            `'${scope}' by vault.yaml. Hub push would reject this write. ` +
            `Ask the hub admin to extend your write grant.`,
        } satisfies ToolError;
      }
    }

    // Inbound edges from the graph index. Surfaced for refusal, or repaired on
    // cascade. The index can lag a freshly-written note (see inboundEdges doc);
    // we re-read each source from disk below so a stale row is harmless.
    //
    // If the index can't be read at all (brand-new vault with no DB yet,
    // corrupt index), we proceed rather than block: the delete is a `git rm`
    // and fully recoverable from history, so the worst case is a dangling
    // reference left in another note — surfaced via indexWarning so the caller
    // can repair it. The ACL gate above (the real security boundary) is
    // independent of the index.
    const refTokens = await noteRefTokens(vaultRoot, args.id, config.directories);
    let inbound: Array<{ source: string; type: string }> = [];
    let indexWarning: string | undefined;
    try {
      inbound = sqliteReader.inboundEdges(vaultRoot, refTokens, args.id);
    } catch {
      indexWarning =
        "Inbound-edge check skipped: the graph index could not be read " +
        "(run `schist ingest` to build it). Any references to this note in " +
        "other notes were not detected or repaired.";
    }

    if (inbound.length > 0 && args.cascade !== true) {
      return {
        error: "INBOUND_EDGES",
        message:
          `Cannot delete '${args.id}': ${inbound.length} note(s) link to it. ` +
          `Remove those connections first, or pass cascade=true to delete and ` +
          `auto-strip the dangling references.`,
        inbound_edges: inbound,
      } satisfies ToolError & { inbound_edges: Array<{ source: string; type: string }> };
    }

    // Cascade: strip dangling connection lines from each distinct linking note.
    const repairs: Array<{ relPath: string; content: string }> = [];
    // Linkers the cascade would rewrite but must not: a first line the hub
    // refuses, or frontmatter the YAML parser cannot read.
    const nonYaml: string[] = [];
    const parseErrors: Array<{ relPath: string; message: string }> = [];
    const stripErrors: Array<{ relPath: string; message: string }> = [];
    const splitErrors: Array<{ relPath: string; message: string }> = [];
    const decodeErrors: Array<{ relPath: string; message: string }> = [];
    if (args.cascade === true && inbound.length > 0) {
      const sources = [...new Set(inbound.map((e) => e.source))];
      for (const source of sources) {
        // The source path comes from the graph index, which indexes EVERY *.md
        // outside hidden dirs — not just configured note dirs. Re-validate it
        // as a note id (and resolve symlinks) before we write to it, so a
        // cascade can't mutate a non-note file or follow a symlink out of the
        // vault. A source that fails validation is skipped, not repaired. #119.
        if (validateNoteId(source, config) !== null) continue;
        let content: string;
        try {
          if (!(await resolvesInsideVault(vaultRoot, source, true))) continue;
          content = await readNoteText(path.join(vaultRoot, source));
        } catch (e: unknown) {
          if (e instanceof NoteDecodeError) {
            // The file exists but is not valid UTF-8, so the cascade cannot
            // read or repair it and the edge stays in the index. Refuse like
            // the other linkers it cannot rewrite, below.
            decodeErrors.push({ relPath: source, message: "it is not valid UTF-8" });
            continue;
          }
          const code = (e as NodeJS.ErrnoException).code;
          if (code !== "ENOENT") decodeErrors.push({ relPath: source, message: code ?? "read failed" });
          continue;
        }
        // Strip both the body `## Connections` lines AND any matching
        // `concepts:` frontmatter entry (ingest derives `references` edges from
        // both; repairing only the body would let the next ingest resurrect a
        // deleted concept — see stripConceptRefs).
        let bodyStripped: string;
        let removed: number;
        try {
          ({ content: bodyStripped, removed } = stripConnectionsTo(content, refTokens));
        } catch (e: unknown) {
          // The strip would change the note's edges in a way it did not
          // mean to (stripConnectionsTo checks its own result).
          stripErrors.push({ relPath: source, message: e instanceof Error ? e.message : String(e) });
          continue;
        }
        if (hasNonYamlOpener(content)) {
          // The hub refuses any pushed note whose first line is `---` plus a
          // language name (`---js`, `---yaml`, #781), and a body repair keeps
          // that line, so the cascade commit would block every later push
          // from this spoke (#789). Ingest reads no frontmatter from such a
          // note (python-frontmatter returns {} metadata), so its index edges
          // come only from the body: a note the body strip leaves unchanged
          // holds a stale row and needs no repair.
          if (removed > 0) nonYaml.push(source);
          continue;
        }
        let repaired: string;
        let changed: boolean;
        try {
          ({ content: repaired, changed } = stripConceptRefs(bodyStripped, refTokens));
        } catch (e: unknown) {
          // The frontmatter may still hold a reference ingest indexed, so the
          // note cannot be repaired safely. Each refusal gets its own advice:
          // - ConnectionWriteError: the rebuilt note would index other edges
          //   than the strip meant (defensive: no input is known to reach it
          //   once parseNoteForRewrite has passed);
          // - FrontmatterSplitError: gray-matter and ingest read different
          //   frontmatter blocks;
          // - anything else: the YAML itself does not parse (js-yaml refuses a
          //   duplicate key that PyYAML and the hub accept). js-yaml's message
          //   continues with a source excerpt; keep its first line.
          const message = e instanceof Error ? e.message : String(e);
          if (e instanceof ConnectionWriteError) {
            stripErrors.push({ relPath: source, message });
          } else if (e instanceof FrontmatterSplitError) {
            splitErrors.push({ relPath: source, message });
          } else {
            parseErrors.push({ relPath: source, message: message.split("\n")[0] });
          }
          continue;
        }
        if (removed > 0 || changed) repairs.push({ relPath: source, content: repaired });
      }

      // Cascade repairs MUTATE other notes — they must each pass the caller's
      // write ACL, or a delete grant becomes a license to edit notes in
      // scopes the caller can't write (which the hub pre-receive would then
      // reject anyway). Refuse the whole cascade if any linker is out of scope.
      if (acl !== null) {
        const denied = [
          ...repairs.map((r) => r.relPath), ...nonYaml, ...parseErrors.map((p) => p.relPath),
          ...stripErrors.map((p) => p.relPath), ...splitErrors.map((p) => p.relPath),
          ...decodeErrors.map((p) => p.relPath),
        ]
          .filter((rel) => !canWrite(acl, aclIdentity, deriveScope(rel)));
        if (denied.length > 0) {
          return {
            error: "ACL_DENIED",
            message:
              `Cascade would modify notes outside your write scope: ${denied.join(", ")}. ` +
              `Clean up those connections yourself, or ask the hub admin to extend your grant.`,
          } satisfies ToolError;
        }
      }

      if (stripErrors.length > 0) {
        return {
          error: "VALIDATION_ERROR",
          message:
            "Cascade cannot remove the connections safely from: " +
            stripErrors.map((p) => `${p.relPath} (${p.message})`).join("; ") +
            " Edit each file directly, commit, then retry the delete.",
        } satisfies ToolError;
      }
      if (decodeErrors.length > 0) {
        return {
          error: "VALIDATION_ERROR",
          message:
            "Cascade cannot read: " +
            decodeErrors.map((p) => `${p.relPath} (${p.message})`).join("; ") +
            ". Check file access or re-save invalid text as UTF-8, then retry the delete.",
        } satisfies ToolError;
      }
      if (splitErrors.length > 0) {
        return {
          error: "VALIDATION_ERROR",
          message:
            "Cascade cannot rewrite the frontmatter of: " +
            splitErrors.map((p) => `${p.relPath} (${p.message})`).join("; ") +
            ". Edit each file directly: rewrite its frontmatter as YAML between plain `---` lines, " +
            "with no line inside it starting with `---`, commit, then retry the delete.",
        } satisfies ToolError;
      }
      if (nonYaml.length > 0 || parseErrors.length > 0) {
        const parts: string[] = [];
        if (nonYaml.length > 0) {
          parts.push(
            `Cascade would rewrite notes whose frontmatter is not YAML: ${nonYaml.join(", ")}. ` +
            `The hub refuses a note whose first line is \`---\` followed by a language name.`,
          );
        }
        if (parseErrors.length > 0) {
          parts.push(
            `Cascade cannot read the frontmatter of: ` +
            parseErrors.map((p) => `${p.relPath} (${p.message})`).join("; ") + ".",
          );
        }
        parts.push(
          `Edit each file directly (update_note cannot read it): rewrite its frontmatter as YAML ` +
          `under a plain \`---\` line, commit, then retry the delete.`,
        );
        return { error: "VALIDATION_ERROR", message: parts.join(" ") } satisfies ToolError;
      }
    }

    let title = args.id;
    try {
      title = (parseNote(await readNoteText(filePath)).metadata.title as string) || args.id;
    } catch {
      // fall back to id for the commit subject
    }

    // Each repair re-strips the linker as read inside the vault lock (#724).
    let lockedTokens = refTokens;
    const result = await deleteNote(
      vaultRoot,
      args.id,
      title,
      owner,
      repairs.map((r) => ({
        relPath: r.relPath,
        transform: (c: string) => stripConceptRefs(stripConnectionsTo(c, lockedTokens).content, lockedTokens).content,
      })),
      refTokens.length > 1 && repairs.length ? async () => {
        const current = await noteRefTokens(vaultRoot, args.id, config.directories);
        lockedTokens = refTokens.filter(token => current.includes(token));
      } : undefined,
    );

    triggerIngestion(vaultRoot);
    triggerSpokePush(vaultRoot);

    const syncWarning = await readSyncWarning(vaultRoot);
    return {
      id: args.id,
      deleted: true,
      commitSha: result.commitSha,
      repaired: result.repaired,
      ...(result.commitWarning ? { commitWarning: result.commitWarning } : {}),
      ...(indexWarning !== undefined ? { indexWarning } : {}),
      ...(syncWarning !== undefined ? { syncWarning } : {}),
    };
  } catch (e: unknown) {
    return normalizeError(e, "GIT_ERROR");
  }
}

/**
 * update_note tool handler (#119). Replaces a note's body and/or patches its
 * frontmatter in place. At least one of `body` / `frontmatter_patch` is
 * required.
 *
 * - `body`: replaces the markdown body verbatim (including any `## Connections`
 *   section — the caller owns the full body when they pass it).
 * - `frontmatter_patch`: shallow-merged into existing frontmatter. A `null`
 *   value deletes that key. Does NOT rename the file even when `title` changes
 *   (filename and title may diverge, same as create_note).
 *
 * Body is left untouched when only `frontmatter_patch` is given, so existing
 * connections survive. The dedup path makes a no-op update return committed:
 * false. Mirrors create_note ordering for the identity / sync / ACL gates.
 */
export async function update_note(
  vaultRoot: string,
  args: {
    owner: string;
    id: string;
    body?: string;
    frontmatter_patch?: Record<string, unknown>;
  },
  config: VaultConfig
): Promise<unknown> {
  try {
    const owner = validateOwner(args.owner);
    const syncDirty = await blockWriteIfSyncDirty(vaultRoot);
    if (syncDirty !== null) return syncDirty;

    if (args.body === undefined && args.frontmatter_patch === undefined) {
      return {
        error: "VALIDATION_ERROR",
        message: "update_note requires at least one of: body, frontmatter_patch",
      } satisfies ToolError;
    }
    if (
      args.frontmatter_patch !== undefined &&
      (typeof args.frontmatter_patch !== "object" ||
        args.frontmatter_patch === null ||
        Array.isArray(args.frontmatter_patch))
    ) {
      return {
        error: "VALIDATION_ERROR",
        message: "frontmatter_patch must be an object",
      } satisfies ToolError;
    }
    const patchError = validateFrontmatterPatch(args.frontmatter_patch, config);
    if (patchError !== null) return patchError;

    const idError = validateNoteId(args.id, config);
    if (idError !== null) return idError;
    const isConcept = isConceptNoteId(args.id);
    if (isConcept && args.frontmatter_patch !== undefined) {
      const legacyDocumentFields = new Set([
        "date", "status", "concepts", "confidence", "file_ref",
      ]);
      for (const [key, value] of Object.entries(args.frontmatter_patch)) {
        if (key === "title") {
          // Concepts require a non-empty title at creation (create_concept);
          // update_note must not be a backdoor to null OR "" it, which would
          // leave a writable-but-invalid concept schema --validate then flags.
          if (typeof value !== "string" || !value.trim()) {
            return {
              error: "VALIDATION_ERROR",
              message: "Concept title is required and cannot be deleted or blanked.",
            } satisfies ToolError;
          }
          continue;
        }
        if (key === "tags") continue;
        if (legacyDocumentFields.has(key) && value === null) continue;
        return {
          error: "VALIDATION_ERROR",
          message:
            "Concept frontmatter may only update title/tags or delete legacy " +
            `document fields; cannot set '${key}'.`,
        } satisfies ToolError;
      }
    }
    if (isConcept && args.body !== undefined && hasConnectionsSection(args.body)) {
      return {
        error: "VALIDATION_ERROR",
        message: "Concept nodes cannot contain an outgoing ## Connections section.",
      } satisfies ToolError;
    }

    const filePath = path.join(vaultRoot, args.id);
    const absVaultRoot = path.resolve(vaultRoot);
    const absFilePath = path.resolve(filePath);
    if (!absFilePath.startsWith(absVaultRoot + path.sep)) {
      return { error: "PATH_TRAVERSAL", message: "Note path is outside vault root" } satisfies ToolError;
    }

    let existing: string;
    try {
      existing = await readNoteText(filePath);
    } catch (e: unknown) {
      if (e instanceof NoteDecodeError) return normalizeError(e);
      return { error: "NOT_FOUND", message: `Note not found: ${args.id}` } satisfies ToolError;
    }

    // #940: a patched `concepts` list may add only concepts that exist; slugs
    // the note already carries stay, so a note can still be edited.
    const patchedConcepts = args.frontmatter_patch?.concepts;
    if (Array.isArray(patchedConcepts)) {
      let present = new Set<string>();
      try {
        const current = parseNote(existing).metadata.concepts;
        if (Array.isArray(current)) {
          present = new Set(current.filter((c): c is string => typeof c === "string").map(normalizeConceptSlug));
        }
      } catch {
        // Unreadable frontmatter grandfathers nothing; the write itself refuses it.
      }
      const unknownError = await unknownConceptsError(
        vaultRoot, config, normalizeConceptSlugs(patchedConcepts as string[]), present,
      );
      if (unknownError !== null) return unknownError;
    }

    // #317: update_note never passes structured connections to buildNote, so
    // a replaced body carries its `## Connections` section to disk verbatim —
    // the same vocabulary bypass as create_note's raw-body path.
    //
    // #363: unlike create_note, GRANDFATHER edges the index already holds for
    // this note (ingest's own record; see tryIndexedEdgeKeys), not lines
    // re-read from the file. This check runs after the read above, so a bad
    // body against a missing note now reports NOT_FOUND first. The index is
    // read before the lock, the same staleness window the commit subject
    // already accepts; the transform validates nothing in-lock.
    if (args.body !== undefined) {
      // Grandfather only edges the index holds for this note (ingest's own
      // record), never lines re-read from the file: a reading of the file
      // that differs from ingest's would grandfather an edge ingest never
      // indexed. Without a readable index nothing is grandfathered, so a new
      // out-of-vocabulary type is refused.
      const grandfathered = sqliteReader.tryIndexedEdgeKeys(vaultRoot, args.id) ?? new Set<string>();
      const bodyConnError = validateBodyConnectionTypes(args.body, config, grandfathered);
      if (bodyConnError !== null) return bodyConnError;
    }

    // Resolve symlinks: validateNoteId + the lexical guard above are purely
    // string-based, so a tracked symlink inside a note dir (e.g.
    // notes/x.md -> ../.git/hooks/post-commit) would pass and the write would
    // follow it out of the vault (arbitrary-file-write / RCE). Compare the
    // real path against the real vault root. #119.
    if (!(await resolvesInsideVault(vaultRoot, args.id))) {
      return { error: "PATH_TRAVERSAL", message: "Note path resolves outside the vault (symlink?)" } satisfies ToolError;
    }

    const acl = loadVaultAcl(vaultRoot);
    if (acl !== null) {
      const scope = deriveScope(args.id);
      const aclIdentity = resolveAclIdentity(owner);
      if (!canWrite(acl, aclIdentity, scope)) {
        return {
          error: "ACL_DENIED",
          message:
            `Identity '${aclIdentity}' is not granted write access to scope ` +
            `'${scope}' by vault.yaml. Hub push would reject this write. ` +
            `Ask the hub admin to extend your write grant.`,
        } satisfies ToolError;
      }
    }

    // Build the new content from the note's FRESH on-disk state, read inside
    // the write lock (see updateNote). Computing it here from `existing` (read
    // before the lock) would let a concurrent delete + rewrite resurrect a
    // just-deleted note with stale content. #119.
    let written: string | undefined;
    const transform = (current: string): string => {
      const { metadata, body } = parseNoteForRewrite(current, "update_note");
      const mergedBody = args.body !== undefined ? args.body : body;
      const mergedMeta: Record<string, unknown> = { ...metadata };
      if (args.frontmatter_patch !== undefined) {
        for (const [key, value] of Object.entries(args.frontmatter_patch)) {
          if (value === null) delete mergedMeta[key];
          // #302: concepts normalize like tags do — see create_note.
          else if (key === "tags") mergedMeta[key] = normalizeTags(value as string[]);
          else if (key === "concepts") mergedMeta[key] = normalizeConceptSlugs(value as string[]);
          else mergedMeta[key] = value;
        }
      }
      // gray-matter parses YAML timestamps into JS Dates; matter.stringify would
      // re-emit them as full ISO datetimes, silently rewriting `date: 2026-06-18`
      // to `2026-06-18T00:00:00.000Z` on EVERY edit (even a body-only one). ingest
      // then stores the changed string, breaking date-equality queries. Coerce any
      // Date back to the date-only string create_note writes. #119.
      for (const [key, value] of Object.entries(mergedMeta)) {
        if (value instanceof Date) mergedMeta[key] = value.toISOString().split("T")[0];
      }
      // No connections arg: mergedBody already carries its own `## Connections`
      // section, so buildNote must not re-append one.
      const out = buildNote(mergedMeta, mergedBody);
      // The written note must index exactly the edges the type check above
      // saw (the new body's), or, for a frontmatter-only patch, the edges the
      // note had: never edges that check did not see.
      const expected: Connection[] =
        args.body !== undefined
          ? scanConnections(splitConnectionLines(normalizeNewlines(args.body))).edges.map((e) => e.connection)
          : scanNoteConnections(current).scan.edges.map((e) => e.connection);
      verifyNoteConnections(out, expected, "update_note");
      written = out;
      return out;
    };

    // Commit subject from the same in-lock read the content is built from.
    const commitTitle = (current: string): string =>
      (parseNote(current).metadata.title as string) || args.id;
    const result = await updateNote(vaultRoot, args.id, commitTitle, owner, transform);

    triggerIngestion(vaultRoot);
    triggerSpokePush(vaultRoot);

    const syncWarning = await readSyncWarning(vaultRoot);
    const writtenWarning =
      written === undefined ? undefined : connectionsWarning(connectionsProblemOf(scanNoteConnections(written).scan));
    return {
      id: args.id,
      updated: result.committed,
      ...(writtenWarning !== undefined ? { connectionsWarning: writtenWarning } : {}),
      commitSha: result.commitSha,
      ...(result.commitWarning ? { commitWarning: result.commitWarning } : {}),
      ...(syncWarning !== undefined ? { syncWarning } : {}),
    };
  } catch (e: unknown) {
    return normalizeError(e, "GIT_ERROR");
  }
}

/**
 * list_concepts tool handler. Runs the cursor pipeline:
 *
 *   canonicalizeQueryHash → (cursor decode + binding OR identical-query
 *   refusal) → SQL fetch (limit+1, with slug ASC tiebreaker in sqlite-reader)
 *   → recordIssued + issueCursor on capped results → { concepts, cursor? }.
 *
 * No verbose mode — per spec, list_* tools are excluded from verbose.
 * queryHash binds to (tags?, search?, limit, owner).
 */
export async function list_concepts(
  vaultRoot: string,
  args: { tags?: string[]; search?: string; limit?: number; cursor?: string }
): Promise<ListConceptsResponse | ToolError> {
  const TOOL_NAME = "list_concepts" as const;

  const activeOwner = resolveActiveOwner();
  // #483: tags are stored normalized (no leading #), so filter on the same form.
  let filterTags: string[] | undefined;
  if (args.tags != null) {
    const tagsError = validateTags(args.tags, "tags");
    if (tagsError !== null) return tagsError;
    filterTags = normalizeTags(args.tags);
  }
  // #936: hash the tags the SQL runs with, so `#foo` and `foo` are one query
  // for cursor binding and the identical-query refusal.
  const ch = canonicalizeQueryHash(
    (filterTags !== undefined ? { ...args, tags: filterTags } : args) as Record<string, unknown>,
    activeOwner,
  );
  if (!ch.ok) return ch.error;
  const queryHash = ch.queryHash;

  // Ingest generation for cursor staleness (#90); see search_notes.
  const generation = await vaultGeneration(vaultRoot);
  let offset = 0;
  let consumingCursor = false;
  if (typeof args.cursor === "string" && args.cursor.length > 0) {
    const d = decodeCursor(args.cursor, TOOL_NAME, generation);
    if (!d.ok) return d.error;
    if (d.queryHash !== queryHash) {
      return {
        error: "CURSOR_QUERY_MISMATCH",
        message: "cursor was issued for a different query — restart pagination from page 1",
      };
    }
    offset = d.offset;
    consumingCursor = true;
  }

  if (!consumingCursor) {
    const refusal = checkRefusal({
      tool: TOOL_NAME,
      queryHash,
      owner: activeOwner,
      vaultRoot,
      verboseEnabled: false,
    });
    if (refusal.refuse) return refusal.error;
  }

  const effectiveLimit = validateLimit(args.limit, 50, 200);

  let concepts: import("./types.js").Concept[];
  try {
    concepts = sqliteReader.listConcepts(vaultRoot, {
      tags: filterTags,
      search: args.search,
      limit: effectiveLimit + 1,
      offset,
    });
  } catch (e: unknown) {
    return normalizeError(e, "INGEST_ERROR");
  }

  const hasMore = concepts.length > effectiveLimit;
  if (hasMore) concepts = concepts.slice(0, effectiveLimit);

  const response: ListConceptsResponse = { concepts };
  if (hasMore) {
    recordIssued({ tool: TOOL_NAME, queryHash, owner: activeOwner, vaultRoot, verboseEnabled: false });
    response.cursor = issueCursor({
      tool: TOOL_NAME,
      queryHash,
      offset: offset + effectiveLimit,
      generation,
    });
  }

  return response;
}

/**
 * query_graph tool handler. Runs the cursor pipeline:
 *
 *   canonicalizeQueryHash → (cursor decode + binding OR identical-query
 *   refusal) → SQL fetch (subquery-wrapped, limit+1) → recordIssued +
 *   issueCursor on capped results → { columns, rows, rowCount, cursor? }.
 *
 * **Breaking change (spec PR 5):** the server wraps every caller query as
 * `SELECT * FROM (<caller_sql>) AS user_query LIMIT :limit OFFSET :offset`.
 * Default outer limit is 100, hard cap 1000. A caller passing
 * `SELECT * FROM docs` on a 1000-doc vault used to get all 1000 rows; it
 * now gets 100 rows + a cursor. The caller's own LIMIT/ORDER BY/OFFSET
 * inside the SQL are respected verbatim.
 *
 * No verbose mode — per spec, `query_graph`'s response shape is the natural
 * unit; "verbose mode" doesn't apply. Concurrent-ingest caveat from the
 * spec's "Concurrent-ingest limitation" subsection applies.
 */
export async function query_graph(
  vaultRoot: string,
  args: { sql: string; params?: unknown[]; limit?: number; cursor?: string }
): Promise<QueryGraphResponse | ToolError> {
  const TOOL_NAME = "query_graph" as const;

  // Step 1: canonicalizeQueryHash. resolveActiveOwner (#115) unifies the
  // env chain across all 5 cursor handlers; NAME → ID → "" for consistency.
  // query_graph has no per-call owner arg (the tool schema doesn't expose
  // one) so resolveActiveOwner is called with no argument.
  const activeOwner = resolveActiveOwner();
  const ch = canonicalizeQueryHash(args as Record<string, unknown>, activeOwner);
  if (!ch.ok) return ch.error;
  const queryHash = ch.queryHash;

  // Step 2: Cursor decoding + queryHash binding check.
  // Ingest generation for cursor staleness (#90); see search_notes.
  const generation = await vaultGeneration(vaultRoot);
  let offset = 0;
  let consumingCursor = false;
  if (typeof args.cursor === "string" && args.cursor.length > 0) {
    const d = decodeCursor(args.cursor, TOOL_NAME, generation);
    if (!d.ok) return d.error;
    if (d.queryHash !== queryHash) {
      return {
        error: "CURSOR_QUERY_MISMATCH",
        message: "cursor was issued for a different query — restart pagination from page 1",
      };
    }
    offset = d.offset;
    consumingCursor = true;
  }

  // Step 3: Identical-query refusal (only when no cursor was presented).
  if (!consumingCursor) {
    const refusal = checkRefusal({
      tool: TOOL_NAME,
      queryHash,
      owner: activeOwner,
      vaultRoot,
      verboseEnabled: false,
    });
    if (refusal.refuse) return refusal.error;
  }

  // Step 4: SQL fetch with limit + 1 to detect hasMore. Default 100, cap 1000.
  const effectiveLimit = validateLimit(args.limit, 100, 1000);

  let result: { columns: string[]; rows: unknown[][]; rowCount: number };
  try {
    result = await sqliteReader.queryGraph(vaultRoot, args.sql, args.params, {
      limit: effectiveLimit + 1,
      offset,
    });
  } catch (e: unknown) {
    return normalizeError(e, "INVALID_SQL");
  }

  const hasMore = result.rowCount > effectiveLimit;
  const pageRows = hasMore ? result.rows.slice(0, effectiveLimit) : result.rows;

  // Step 5: Cursor issuance + recordIssued (carve-out #114: only on hasMore).
  let cursor: string | undefined;
  if (hasMore) {
    recordIssued({
      tool: TOOL_NAME,
      queryHash,
      owner: activeOwner,
      vaultRoot,
      verboseEnabled: false,
    });
    cursor = issueCursor({
      tool: TOOL_NAME,
      queryHash,
      offset: offset + effectiveLimit,
      generation,
    });
  }

  const response: QueryGraphResponse = {
    columns: result.columns,
    rows: pageRows,
    rowCount: pageRows.length,
  };
  if (cursor !== undefined) response.cursor = cursor;
  return response;
}

/**
 * compose_brief is a read-only context packer for external filing workflows.
 * It does not create GitHub/Jira/etc. issues; it returns markdown plus metadata
 * for the caller to edit and file with their preferred tool.
 */
export async function compose_brief(
  vaultRoot: string,
  args: {
    topic: string;
    scope?: string[];
    related_notes?: string[];
    related_external?: string[];
    session_paths?: boolean;
  }
): Promise<ComposeBriefResponse | ToolError> {
  if (typeof args.topic !== "string" || args.topic.trim().length === 0) {
    return { error: "VALIDATION_ERROR", message: "topic is required" };
  }
  if (args.session_paths !== undefined && typeof args.session_paths !== "boolean") {
    return { error: "VALIDATION_ERROR", message: "session_paths must be a boolean" };
  }

  const scope = ensureStringArray(args.scope, "scope");
  if (!Array.isArray(scope)) return scope;
  const pinned = ensureStringArray(args.related_notes, "related_notes");
  if (!Array.isArray(pinned)) return pinned;
  const relatedExternal = ensureStringArray(args.related_external, "related_external");
  if (!Array.isArray(relatedExternal)) return relatedExternal;

  const byId = new Map<string, BriefNote>();
  const tagCounts = new Map<string, number>();

  try {
    // searchNotes ranks globally; scope is applied in-memory below via
    // matchesScopePath (a path-prefix test, not the exact docs.scope column
    // searchNotes filters on). When a scope is requested, over-fetch so the
    // top window isn't fully consumed by higher-ranked out-of-scope notes,
    // which would otherwise leave the brief with zero topic matches (see #232).
    const searchLimit = scope.length > 0 ? Math.min(60, 12 * (scope.length + 4)) : 12;
    const searchRows = sqliteReader.searchNotes(vaultRoot, args.topic, { limit: searchLimit });
    for (const row of searchRows) {
      if (!matchesScopePath(row.id, scope)) continue;
      if (!byId.has(row.id)) byId.set(row.id, briefNoteFromSearch(row, "topic search"));
      addTags(tagCounts, row.tags);
      if (byId.size >= 5) break;
    }

    // No scope filter here (#259): scope narrows DISCOVERY (topic search
    // above, graph expansion below); related_notes is an explicit caller
    // directive — the caller already decided these belong in the brief, and
    // silently dropping them produced briefs missing requested context.
    for (const id of pinned) {
      const note = sqliteReader.getNote(vaultRoot, id);
      if (!note) continue;
      byId.set(id, briefNoteFromNote(note, "pinned"));
      addTags(tagCounts, note.tags);
    }

    // Cap the graph-expansion seeds. queryGraph binds the seed list three
    // times plus its own LIMIT/OFFSET (3 × seeds + 2 parameters); past ~332
    // seeds that exceeds SQLite's default 999-variable limit and surfaces as
    // an opaque INGEST_ERROR ("too many SQL variables"). A large related_notes
    // list (each added to byId above) is the usual trigger. Bounding the seeds
    // here loses nothing: the final brief is sliced to 10 notes regardless, and
    // pinned notes already sit in byId whether or not they seed graph lookups
    // (see #231).
    const MAX_GRAPH_SEEDS = 200;
    const seedIds = [...byId.keys()].slice(0, MAX_GRAPH_SEEDS);
    if (seedIds.length > 0) {
      const placeholders = seedIds.map(() => "?").join(", ");
      const graph = await sqliteReader.queryGraph(
        vaultRoot,
        `
          SELECT e.source, e.target, e.type, d.id, d.title, d.tags, d.body
          FROM edges e
          JOIN docs d
            ON d.id = CASE WHEN e.source IN (${placeholders}) THEN e.target ELSE e.source END
          WHERE e.source IN (${placeholders}) OR e.target IN (${placeholders})
          ORDER BY d.date DESC, d.id ASC
        `,
        [...seedIds, ...seedIds, ...seedIds],
        { limit: 10 },
      );
      const idx = Object.fromEntries(graph.columns.map((col, i) => [col, i]));
      for (const row of graph.rows) {
        const id = row[idx.id] as string;
        if (!id || byId.has(id) || !matchesScopePath(id, scope)) continue;
        const title = (row[idx.title] as string) || id;
        const body = (row[idx.body] as string) || "";
        const edgeType = (row[idx.type] as string) || "related";
        byId.set(id, {
          id,
          title,
          reason: `graph ${edgeType}`,
          tags: typeof row[idx.tags] === "string" ? JSON.parse(row[idx.tags] as string) : [],
          annotation: oneLine(body) || title,
        });
        addTags(tagCounts, row[idx.tags]);
      }
    }
  } catch (e: unknown) {
    return normalizeError(e, "INGEST_ERROR");
  }

  const relatedNotes = [...byId.values()].slice(0, 10);
  const recentOutcome = args.session_paths === false
    ? { ok: true, rows: [] }
    : await recentAddedPaths(vaultRoot, scope);
  const recent = recentOutcome.rows;
  const suggestedTags = [...tagCounts.entries()]
    .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
    .slice(0, 8)
    .map(([tag]) => tag);
  const crossRefs = [...new Set([...relatedExternal, ...relatedNotes.map((note) => note.id)])];

  const noteLines = relatedNotes.length > 0
    ? relatedNotes.map((note) => `- \`${note.id}\` — ${note.title}: ${note.annotation} (${note.reason})`)
    : ["- None found."];
  const pathLines = recent.length > 0
    ? recent.map((entry) => `- Added: \`${entry.path}\` @ \`${entry.commit || "unknown"}\``)
    : [recentOutcome.ok
        ? "- None found in recent local git history."
        : "- Recent git history unavailable (git log failed or timed out) — not necessarily empty."];
  const refLines = crossRefs.length > 0
    ? crossRefs.map((ref) => `- ${ref}`)
    : ["- None identified."];

  const markdown = [
    "## Summary",
    args.topic.trim(),
    "",
    "## Related vault notes",
    ...noteLines,
    "",
    "## Recent session context",
    ...pathLines,
    "",
    "## Suggested cross-references",
    ...refLines,
    "",
    "## Acceptance criteria",
    "- [ ] Fill in the concrete acceptance criteria before filing.",
    "",
    "## Repro / evidence",
    "- Fill in commands, paths, logs, or screenshots before filing.",
  ].join("\n");

  return {
    markdown,
    suggested_tags: suggestedTags,
    cross_refs: crossRefs,
    related_notes: relatedNotes.map(({ id, title, reason }) => ({ id, title, reason })),
    recent_paths: recent,
    ...(recentOutcome.ok ? {} : { recent_paths_unavailable: true as const }),
  };
}

// Snippet budget for get_context's recentMemory entries (docs/data-model.md
// D4). Half of search_memory's 200 — the block is an orientation teaser;
// full rows come from search_memory.
const RECENT_MEMORY_SNIPPET_CODE_POINTS = 100;

/**
 * get_context tool handler. Adopts reason-string verbose (#50 PR 7) and the
 * recentMemory block (docs/data-model.md D4, slice C).
 *
 *   parseVerbose → memory-owner resolution → effective-depth resolution →
 *   spoke pull → sentinel read → SQLite read → recentMemory append →
 *   optional logVerbose + noteHighFrequency → assemble response.
 *
 * Soft-downgrade semantics (spec §"Reason-string verbose"):
 *   - depth="full" + valid verbose (≥12 cp) → run tagCloud, log audit line.
 *   - depth="full" + missing/whitespace verbose → silently run as depth="standard"
 *     and attach a verboseNote hinting at the upgrade path. NOT an error —
 *     callers that lazily ask for "full" should still get a usable response.
 *   - depth=anything + verbose: true (boolean) or <12 cp string → INVALID_ARG.
 *     parseVerbose rejects type/length misuse identically; no per-depth bypass.
 *   - depth!="full" + valid verbose → verbose validated for type only; ignored
 *     semantically (no logVerbose). Matches search_memory's "validate first" pattern.
 */
export async function get_context(
  vaultRoot: string,
  args: { depth?: "minimal" | "standard" | "full"; verbose?: string; owner?: string }
): Promise<GetContextResponse | ToolError> {
  const TOOL_NAME = "get_context" as const;

  // Step 1: parseVerbose. Reject INVALID_ARG (boolean / non-string / too-short)
  // before any I/O. Whitespace-only and omitted both return { enabled: false }
  // with no error — handled identically below as "no verbose intent."
  const v = parseVerbose(args.verbose);
  if ("error" in v) return v.error;
  const verboseEnabled = v.enabled;
  const verboseReason: string | undefined = v.enabled ? v.reason : undefined;

  // Step 2: memory-owner resolution for the recentMemory block (slice C,
  // docs/data-model.md D4). Mirrors the memory write tools' identity policy:
  // an explicit `owner` arg goes through validateOwner (SCHIST_ALLOWED_AGENTS
  // allowlist when defined, else exact SCHIST_AGENT_ID match) and is rejected
  // up front — before any I/O — like the parseVerbose gate above. When
  // omitted, fall back to SCHIST_AGENT_ID (the memory identity axis;
  // SCHIST_AGENT_NAME is the vault.yaml axis and deliberately not consulted —
  // agent_memory.owner rows are stamped with validateOwner-checked ids). No
  // resolvable owner just means no recentMemory block: reads never require
  // identity to be configured.
  //
  // BOTH paths gate through validateOwner, but fail differently on purpose:
  // an explicit arg is a caller assertion, so rejecting it loudly is right;
  // the env fallback is ambient config, so an inconsistent pair (e.g.
  // SCHIST_ALLOWED_AGENTS set without SCHIST_AGENT_ID in it) degrades to an
  // absent block instead. Skipping validation on the fallback would let an
  // identity the allowlist refuses to write as still read its memory back —
  // the asymmetric-gating trap (PR #175): trigger and recovery must be gated
  // identically, and here the "recovery" is the always-safe absent block.
  let memoryOwner: string | undefined;
  if (args.owner !== undefined) {
    try {
      memoryOwner = validateOwner(args.owner);
    } catch (e: unknown) {
      return normalizeError(e, "VALIDATION_ERROR");
    }
  } else {
    const envAgentId = process.env.SCHIST_AGENT_ID?.trim();
    if (envAgentId) {
      try {
        memoryOwner = validateOwner(envAgentId);
      } catch {
        // Degrade, never error: a broken identity config must not break
        // vault context reads any more than a broken memory DB does.
      }
    }
  }

  // Step 3: effective depth resolution. If the caller asked for "full" but
  // didn't supply a valid verbose reason, downgrade to "standard" and prepare
  // a soft hint. Any other (depth, verbose) combination passes through.
  const requestedDepth = args.depth ?? "minimal";
  let effectiveDepth: "minimal" | "standard" | "full" = requestedDepth;
  let downgradeNote: string | undefined;
  if (requestedDepth === "full" && !verboseEnabled) {
    effectiveDepth = "standard";
    downgradeNote =
      'depth="full" requires verbose: "<reason ≥12 chars>"; downgraded to "standard"';
  }

  await maybeSpokePull(vaultRoot);

  // Step 4: Surface any pending background-sync-failure sentinel without
  // clearing it. A dirty spoke should stay machine-readable until a successful
  // push path (`triggerSpokePush` or `sync_retry`) clears the sentinel; merely
  // reading context is not proof that local commits reached the hub.
  let syncWarning: string | undefined;
  syncWarning = await readSyncWarning(vaultRoot);

  // Step 5: SQLite read at effectiveDepth.
  let context: Record<string, unknown>;
  try {
    context = sqliteReader.getContext(vaultRoot, effectiveDepth) as Record<string, unknown>;
  } catch (e: unknown) {
    const err = normalizeError(e, "INGEST_ERROR");
    return syncWarning ? { ...err, syncWarning } : err;
  }
  if (syncWarning) context.syncWarning = syncWarning;

  // Step 6: recentMemory append (slice C, docs/data-model.md D4) — the
  // ephemeral fuel station, namespaced under its own key so vault-derived
  // fields and agent memory stay visually distinct. standard/full only;
  // "minimal" stays counts-only. getRecentMemory returns null — and the
  // block stays ABSENT, never an error — when the memory DB is missing,
  // unreadable, or lacks the agent_memory table: a broken fuel station must
  // not break vault context reads. Reachable-but-empty memory yields
  // entries: [] (a present block), which is deliberately distinct from
  // "unavailable".
  if (effectiveDepth !== "minimal" && memoryOwner !== undefined) {
    const memoryEntries = sqliteReader.getRecentMemory(memoryOwner);
    if (memoryEntries !== null) {
      context.recentMemory = {
        owner: memoryOwner,
        entries: memoryEntries.map((entry) => ({
          ...entry,
          content: snippetContent(entry.content, RECENT_MEMORY_SNIPPET_CODE_POINTS),
        })),
      };
    }
  }

  // Step 7: verbose audit log + rate-limit hint (only on the true depth="full"
  // path — downgraded calls already carry a verboseNote).
  let freqNote: string | undefined;
  const activeOwner = resolveActiveOwner();
  if (effectiveDepth === "full" && verboseEnabled && verboseReason !== undefined) {
    logVerbose({ tool: TOOL_NAME, owner: activeOwner, reason: verboseReason });
    const note = noteHighFrequency({
      tool: TOOL_NAME,
      owner: activeOwner,
      reason: verboseReason,
    });
    if (note !== null) freqNote = note;
  }

  // Step 8: assemble response. verboseNote is set if either (a) the call was
  // downgraded, or (b) the rate-limit tracker fired. Concatenate when both.
  const verboseNote =
    downgradeNote !== undefined && freqNote !== undefined
      ? `${downgradeNote}; ${freqNote}`
      : downgradeNote ?? freqNote;
  if (verboseNote !== undefined) context.verboseNote = verboseNote;

  return context as GetContextResponse;
}

// ── Memory V2 Tools ────────────────────────────────────────────────────────

// READ-ONLY memory tools (no capability gate)

/**
 * search_memory tool handler. Runs the protocol pipeline:
 *
 *   parseVerbose → canonicalizeQueryHash → (cursor decode + binding OR
 *   identical-query refusal) → SQL fetch (limit+1) → snippet vs full content
 *   → recordIssued + issueCursor on capped results → logVerbose +
 *   noteHighFrequency on verbose → { entries, cursor?, verboseNote? }.
 *
 * All 8 stages are implemented in this file; see the numbered Step comments
 * inline. This handler is the prototype for the cursor-adopting tools:
 * search_notes (landed in PR 4) and query_graph (landed in PR 5 — both
 * defined above), then list_concepts, get_context.
 */
export async function search_memory(
  // Was `_vaultRoot` (underscore-unused) — now consumed as a refusal-LRU key
  // segment (#113) so multi-vault deployments don't see cross-vault refusal
  // collision. The memory DB itself is still at the separate path resolved
  // inside sqliteReader (process.env.SCHIST_MEMORY_DB or ~/.openclaw/...).
  vaultRoot: string,
  args: {
    query?: string;
    owner?: string;
    entry_type?: string;
    date_from?: string;
    date_to?: string;
    limit?: number;
    cursor?: string;
    verbose?: string;
  }
): Promise<SearchMemoryResponse | ToolError> {
  const TOOL_NAME = "search_memory" as const;

  // Step 1: parseVerbose. Reject INVALID_ARG before any SQL or canonicalize work.
  const v = parseVerbose(args.verbose);
  if ("error" in v) return v.error;
  const verboseEnabled = v.enabled;
  const verboseReason: string | undefined = v.enabled ? v.reason : undefined;

  // Step 2: canonicalizeQueryHash. resolveActiveOwner (#115) unifies the
  // env chain across all 5 cursor handlers; NAME → ID → "". search_memory
  // has no per-call owner arg (the `args.owner` is a FILTER on entries,
  // not the caller identity — see schema).
  const activeOwner = resolveActiveOwner();
  const ch = canonicalizeQueryHash(args as Record<string, unknown>, activeOwner);
  if (!ch.ok) return ch.error;
  const queryHash = ch.queryHash;

  // Step 3: Cursor decoding + queryHash binding check.
  // Binding policy: current call's computed queryHash MUST equal the cursor's
  // encoded queryHash. Mismatch → CURSOR_QUERY_MISMATCH (distinct from
  // CURSOR_INVALID_SIGNATURE which is HMAC-fail; see #112 for the disambiguation).
  let offset = 0;
  let consumingCursor = false;
  if (typeof args.cursor === "string" && args.cursor.length > 0) {
    const d = decodeCursor(args.cursor, TOOL_NAME);
    if (!d.ok) return d.error;
    if (d.queryHash !== queryHash) {
      return {
        error: "CURSOR_QUERY_MISMATCH",
        message: "cursor was issued for a different query — restart pagination from page 1",
      };
    }
    offset = d.offset;
    consumingCursor = true;
  }

  // Step 4: Identical-query refusal (only when no cursor was presented).
  // The verbose-newly-set bypass is enforced inside checkRefusal — false→true
  // bypasses, true→true and true→false remain refused (spec line 145 + the
  // PR 2 protocol unit tests at protocol/cursor.test.ts).
  if (!consumingCursor) {
    const refusal = checkRefusal({
      tool: TOOL_NAME,
      queryHash,
      owner: activeOwner,
      vaultRoot,
      verboseEnabled,
    });
    if (refusal.refuse) return refusal.error;
  }

  // Step 5: SQL fetch with limit + 1 to detect hasMore. Default 50, cap 200.
  const effectiveLimit = validateLimit(args.limit, 50, 200);

  let rows: import("./types.js").MemoryEntry[];
  try {
    rows = sqliteReader.searchMemory({
      query: args.query,
      owner: args.owner,
      entry_type: args.entry_type,
      date_from: args.date_from,
      date_to: args.date_to,
      limit: effectiveLimit + 1,
      offset,
    });
  } catch (e: unknown) {
    return normalizeError(e, "INVALID_SQL");
  }

  const hasMore = rows.length > effectiveLimit;
  const pageRows = hasMore ? rows.slice(0, effectiveLimit) : rows;

  // Step 6: Snippet vs full content. Default response carries a 200-cp
  // snippet; verbose mode returns the full content. snippetContent preserves
  // the original string when it fits (no decompose/recompose round-trip).
  const entries = verboseEnabled
    ? pageRows
    : pageRows.map(r => ({ ...r, content: snippetContent(r.content) }));

  // Step 7: Cursor issuance + recordIssued (only when this page was capped).
  // recordIssued's verboseEnabled is the state of THIS call (the call that
  // issued the cursor) — checkRefusal compares it to the next call's state.
  let cursor: string | undefined;
  if (hasMore) {
    // recordIssued runs before issueCursor. issueCursor is pure (HMAC + base64
    // encoding of a known-good payload) and cannot throw under normal
    // operation. If a future implementer makes issueCursor fallible, flip
    // these two so the LRU isn't left with a phantom record.
    recordIssued({
      tool: TOOL_NAME,
      queryHash,
      owner: activeOwner,
      vaultRoot,
      verboseEnabled,
    });
    cursor = issueCursor({
      tool: TOOL_NAME,
      queryHash,
      offset: offset + effectiveLimit,
    });
  }

  // Step 8: Verbose audit log + frequency tracker.
  let verboseNote: string | undefined;
  // The verboseReason !== undefined check is defensive — when v.enabled is
  // true, parseVerbose guarantees v.reason is a string. Keeping the explicit
  // check helps TypeScript narrow `verboseReason` to `string` inside the
  // block without an assertion. Copy-paste this pattern into PRs 4–7.
  if (verboseEnabled && verboseReason !== undefined) {
    logVerbose({ tool: TOOL_NAME, owner: activeOwner, reason: verboseReason });
    const note = noteHighFrequency({
      tool: TOOL_NAME,
      owner: activeOwner,
      reason: verboseReason,
    });
    if (note !== null) verboseNote = note;
  }

  const response: SearchMemoryResponse = { entries };
  if (cursor !== undefined) response.cursor = cursor;
  if (verboseNote !== undefined) response.verboseNote = verboseNote;

  // Step 9: zero-hit diagnosis (#563). Only for an empty FIRST page of a
  // multi-term query — a later page legitimately runs out of rows, and that
  // is not a mystery worth explaining. See diagnoseZeroHits for the incident.
  if (entries.length === 0 && offset === 0 && typeof args.query === "string" && args.query.trim()) {
    const d = sqliteReader.diagnoseZeroHits({
      query: args.query,
      owner: args.owner,
      entry_type: args.entry_type,
      date_from: args.date_from,
      date_to: args.date_to,
    });
    if (d !== null) {
      const perTerm = d.terms.map(t => `"${t.term}"=${t.count}`).join(", ")
        + (d.truncatedTerms > 0 ? ` (+${d.truncatedTerms} more term(s) not counted)` : "");
      const anyTermMatches = d.terms.some(t => t.count > 0);
      response.zeroHitDiagnostic =
        `All terms must match: the query is an implicit AND of quoted phrases, ` +
        `so one absent term zeroes the whole result. Per-term matches: ${perTerm}. ` +
        `${d.totalUnderFilters} entr${d.totalUnderFilters === 1 ? "y" : "ies"} exist under ` +
        `the same non-query filters. ` +
        (d.totalUnderFilters === 0
          ? "The store really is empty for these filters."
          : anyTermMatches
            ? "So the store is NOT empty — narrow term combination, not a missing write. Retry with fewer terms."
            // `anyTermMatches` only speaks for the terms that were COUNTED, and
            // diagnoseZeroHits caps that at MAX_DIAGNOSED_TERMS. With terms left
            // over, "no single term matches" is a claim about data we never
            // looked at — and it steers the agent the wrong way, telling it to
            // reword (keeping the terms proven not to match) when the right move
            // is to drop terms until the unchecked ones are in view (#580).
            : d.truncatedTerms > 0
              ? `None of the ${d.terms.length} term(s) checked matched individually, but ${d.truncatedTerms} term(s) were not checked — retry with fewer terms to find which ones match.`
              : "No single term matches either; try different wording rather than fewer terms.");
    }
  }
  return response;
}

export async function get_agent_state(
  _vaultRoot: string,
  args: { key: string }
): Promise<unknown> {
  try {
    return sqliteReader.getAgentState(args.key);
  } catch (e: unknown) {
    return normalizeError(e, "INVALID_SQL");
  }
}

// WRITE memory tools (require write capability gate)

export async function add_memory(
  _vaultRoot: string,
  args: {
    owner: string;
    entry_type: string;
    content: string;
    date?: string;
    tags?: string[];
    related_doc?: string;
    source_ref?: string;
    confidence?: string;
  }
): Promise<unknown> {
  try {
    // Canonicalize so `agent_memory.owner` stores the trimmed form — pre-#131
    // a caller passing "atwood " would have been silently accepted (allowlist
    // already trimmed at parse time) and stored under a key that diverges
    // from every "atwood" write by the same agent.
    const owner = validateOwner(args.owner);
    // related_doc is the memory → vault back-reference (docs/data-model.md
    // D4): shape-validated here, never existence-checked — see
    // validateRelatedDoc. `!= null` treats a JSON null like an omission
    // (both mean "no back-reference"; addMemory stores NULL either way).
    if (args.related_doc != null) {
      const relatedDocError = validateRelatedDoc(args.related_doc);
      if (relatedDocError !== null) return relatedDocError;
    }
    return sqliteReader.addMemory({ ...args, owner });
  } catch (e: unknown) {
    return normalizeError(e, "VALIDATION_ERROR");
  }
}

export async function set_agent_state(
  _vaultRoot: string,
  args: { key: string; value: unknown; owner: string; ttl_hours?: number }
): Promise<unknown> {
  try {
    const owner = validateOwner(args.owner);
    return sqliteReader.setAgentState(args.key, args.value, owner, args.ttl_hours);
  } catch (e: unknown) {
    return normalizeError(e, "VALIDATION_ERROR");
  }
}

export async function delete_agent_state(
  _vaultRoot: string,
  args: { key: string; owner: string }
): Promise<unknown> {
  try {
    const owner = validateOwner(args.owner);
    return sqliteReader.deleteAgentState(args.key, owner);
  } catch (e: unknown) {
    return normalizeError(e, "VALIDATION_ERROR");
  }
}

export async function add_concept_alias(
  vaultRoot: string,
  args: { duplicate_slug: string; canonical_slug: string; reason?: string; created_by: string }
): Promise<unknown> {
  try {
    const createdBy = validateOwner(args.created_by);
    // #338/#317: create/update/delete normalize concept slugs before they hit
    // the index (#302/#303), so an alias stored raw ("Neural Networks") can
    // never match a concepts row — the FK insert fails at best, and at worst
    // the next ingest garbage-collects the orphan row silently. Normalize
    // both sides at the same boundary the other write tools use.
    const duplicateSlug = normalizeConceptSlug(args.duplicate_slug);
    const canonicalSlug = normalizeConceptSlug(args.canonical_slug);
    if (duplicateSlug === "" || canonicalSlug === "") {
      return {
        error: "VALIDATION_ERROR",
        message: "duplicate_slug and canonical_slug must be non-empty after normalization",
      } satisfies ToolError;
    }
    // Compared post-normalization so case/whitespace variants of the same
    // slug are caught too. A self-alias is semantically void and would loop
    // any resolver (#490/#495).
    if (duplicateSlug === canonicalSlug) {
      return {
        error: "VALIDATION_ERROR",
        message:
          `duplicate_slug and canonical_slug both normalize to '${duplicateSlug}' — ` +
          `an alias must map one slug to a different canonical slug`,
      } satisfies ToolError;
    }
    return sqliteReader.addConceptAlias(vaultRoot, duplicateSlug, canonicalSlug, args.reason, createdBy);
  } catch (e: unknown) {
    // Index contention (second MCP server, ingest mid-rebuild) is transient:
    // surface it as retryable WRITE_TIMEOUT, not a VALIDATION_ERROR the
    // caller would treat as a bug in their arguments.
    const code = (e as { code?: string }).code;
    if (typeof code === "string" && (code.startsWith("SQLITE_BUSY") || code === "SQLITE_LOCKED")) {
      return {
        error: "WRITE_TIMEOUT",
        message: "index is busy (concurrent write or ingest rebuild) — retry the call",
      } satisfies ToolError;
    }
    return normalizeError(e, "VALIDATION_ERROR");
  }
}
