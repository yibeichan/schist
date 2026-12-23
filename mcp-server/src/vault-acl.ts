// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * vault.yaml ACL read-side — TypeScript port of cli/schist/acl.py.
 *
 * Only the read path is ported (loadVaultAcl, canWrite, scopeMatches,
 * deriveScope). The hub's pre-receive remains the trust boundary that
 * validates vault.yaml content; this module is a UX optimisation that
 * fails fast locally before a doomed commit lands.
 *
 * Parity with the Python implementation is pinned by the shared fixtures
 * in cli/schist/acl-fixtures/, loaded by both
 * mcp-server/tests/vault-acl.test.ts and cli/tests/test_acl_parity.py.
 *
 * The participant-identity gates were added for #160.
 */

import { readFileSync } from "fs";
import * as path from "path";
import { load as yamlLoad } from "js-yaml";

/**
 * Participant-name syntax, mirrored verbatim from cli/schist/acl.py NAME_RE.
 * A name is a lowercase letter followed by lowercase letters, digits, hyphens.
 */
const NAME_RE = /^[a-z][a-z0-9-]*$/;

/**
 * YAML 1.1 scalar tokens that js-yaml (YAML 1.2 core schema) keeps as the
 * literal string but the hub's PyYAML `safe_load` (YAML 1.1) coerces to a
 * bool / None. Used as a participant name + access key these pass NAME_RE on
 * this side yet make the hub's strict parser reject the file (a bool/None key
 * never matches the string participant set) — a false grant. Reject them so
 * loadVaultAcl fails open in parity with the hub. Only lowercase forms appear
 * here: case variants (Yes, NO, …) already fail NAME_RE, and a non-matching
 * access key is caught by the gate-4 set check.
 */
const YAML11_RESERVED = new Set(["true", "false", "yes", "no", "on", "off", "null"]);

export interface AccessEntry {
  read: string[];
  write: string[];
}

export interface VaultAcl {
  access: Record<string, AccessEntry>;
}

export function scopeMatches(allowed: string[], target: string): boolean {
  for (const scope of allowed) {
    if (scope === "*") return true;
    if (scope === target) return true;
    if (target.startsWith(scope + "/")) return true;
  }
  return false;
}

export function canWrite(acl: VaultAcl, identity: string, scope: string): boolean {
  const entry = acl.access[identity];
  if (!entry) return false;
  return scopeMatches(entry.write, scope);
}

// Same lists as cli/schist/acl.py; acl-fixtures/agent-files.cases.json pins them.
const AGENT_FILE_NAMES = new Set([
  "agents.md", "agents.override.md", "claude.md", "claude.local.md", "gemini.md",
  ".mcp.json", "opencode.json", "opencode.jsonc", ".cursorrules",
]);
const AGENT_DIR_NAMES = new Set([
  ".agents", ".claude", ".codex", ".cursor", ".gemini", ".opencode",
]);
const AGENT_FILE_EXEMPT_DIR = "shared/skills";
const IGNORED_IN_NAMES = /[\u200c-\u200f\u202a-\u202e\u206a-\u206f\ufeff]/g;

/**
 * Whether only a `*` writer may change this path: an agent instruction or
 * configuration file outside shared/skills. Mirrors acl.py:is_agent_file.
 */
export function isAgentFile(filepath: string): boolean {
  const normalized = path.posix.normalize(filepath);
  if (normalized.startsWith(AGENT_FILE_EXEMPT_DIR + "/")) return false;
  const parts = normalized
    .split("/")
    .map((part) => part.replace(IGNORED_IN_NAMES, "").normalize("NFKC").toLowerCase());
  return AGENT_FILE_NAMES.has(parts[parts.length - 1]) || parts.some((part) => AGENT_DIR_NAMES.has(part));
}

/** Whether the hub would accept a change to this file from this identity. */
export function canWritePath(acl: VaultAcl, identity: string, filepath: string): boolean {
  if (isAgentFile(filepath) && !acl.access[identity]?.write.includes("*")) return false;
  return canWrite(acl, identity, deriveScope(filepath));
}

/**
 * Resolve the identity used for the vault.yaml ACL lookup — the SAME identity
 * the hub's pre-receive resolves (cli/schist/pre_receive.py:resolve_identity):
 * SCHIST_IDENTITY, then GL_USER. This is the per-MACHINE/spoke identity that
 * `schist sync push` forwards to the hub — NOT the per-AGENT SCHIST_AGENT_ID.
 *
 * vault.yaml's `access` map is keyed by machine identity (e.g. `dragonfly`),
 * so the local intersection (#155) must look up the machine identity too;
 * keying it on the agent owner (e.g. `claude-desktop`) produces a FALSE
 * ACL_DENIED on writes the hub would actually accept.
 *
 * Falls back to `fallback` (the calling agent's owner id) only when no machine
 * identity is configured — preserving single-axis deployments where the
 * vault.yaml participant is named after the agent.
 *
 * Known gap (pre-existing): on a SPOKE with neither env var set, this falls
 * back to owner and may locally ALLOW a write the hub then rejects ("cannot
 * determine push identity", pre_receive.py:286). That surfaces as a delayed
 * push failure / syncWarning rather than an upfront ACL_DENIED — git stays
 * canonical, so it's a sync hiccup, not corruption. A misconfigured spoke is
 * the real fault; `schist doctor` is the place to fail-fast on it.
 */
export function resolveAclIdentity(fallback: string): string {
  return process.env.SCHIST_IDENTITY || process.env.GL_USER || fallback;
}

/**
 * Derive the ACL scope from a file path. Mirrors
 * cli/schist/pre_receive.py:derive_scope verbatim.
 *
 *   notes/2026-05-28-foo.md   → "notes"
 *   projects/foo/bar.md        → "projects/foo"
 *   vault.yaml                 → ""        (root-level)
 *
 * The returned scope is the directory portion of the path, POSIX-
 * normalised so callers that pass "./foo" get the same answer as "foo".
 * Path-traversal segments are NOT defended against here; the upstream
 * assertPathSafe guard in git-writer.ts rejects "../" before this is
 * reached.
 */
export function deriveScope(filepath: string): string {
  const normalized = path.posix.normalize(filepath);
  const parent = path.posix.dirname(normalized);
  return parent === "." ? "" : parent;
}

function isENOENT(e: unknown): boolean {
  return e !== null && typeof e === "object" && "code" in e &&
    (e as { code: string }).code === "ENOENT";
}

/**
 * Read <vaultRoot>/vault.yaml and return a minimal VaultAcl.
 *
 * Returns null in three "fall-open" cases (the caller skips the ACL
 * check entirely):
 *   1. vault.yaml does not exist (backward compat — standalone vaults,
 *      pre-vault.yaml deployments, existing MCP test fixtures).
 *      If vault.yaml is ever made mandatory (e.g. a future schist v0.3
 *      invariant), remove this branch and let the caller throw.
 *   2. vault.yaml is unreadable / unparseable as YAML — warn + skip.
 *   3. vault.yaml is valid YAML but missing the 'access' mapping —
 *      warn + skip.
 *   4. vault.yaml fails an identity-layer invariant the hub enforces —
 *      'participants' absent/empty, a malformed/reserved/duplicate participant
 *      name, or participant-names != access-keys as sets — warn + skip.
 *      ("Reserved" = a YAML 1.1 bool/null token like yes/no/on/off/true/
 *      false/null, which the hub's PyYAML coerces to a non-string; js-yaml
 *      keeps it a string, so we must reject it for parity.)
 *      Participant attributes and grant content (scope syntax, read/write
 *      shape, rate_limits) are NOT checked here; they remain hub-only, so a
 *      vault.yaml that is identity-valid but attribute/content-invalid can
 *      still yield a local grant the hub rejects (documented residual, #160).
 *      Note: a content-invalid access entry (e.g. a non-mapping value) is
 *      dropped from the returned map rather than skipped, so it surfaces as a
 *      local ACL_DENIED here, not a fall-open — still never a false grant.
 *
 * Asymmetric with cli/schist/rate_limit.py (fail-closed) by design:
 * the MCP-side check is a UX optimisation; the hub's pre-receive is
 * the trust boundary. Logging-and-skipping matches the existing
 * fail-open posture in tools.ts:loadCanonicalDirectories.
 */
export function loadVaultAcl(vaultRoot: string): VaultAcl | null {
  const aclPath = path.join(vaultRoot, "vault.yaml");
  let raw: unknown;
  try {
    raw = yamlLoad(readFileSync(aclPath, "utf-8"));
  } catch (e) {
    if (isENOENT(e)) return null;
    const msg = e instanceof Error ? e.message : String(e);
    console.warn(`schist: vault.yaml unreadable (${msg}); skipping local ACL check.`);
    return null;
  }

  if (
    !raw || typeof raw !== "object" ||
    !("access" in (raw as object)) ||
    typeof (raw as { access: unknown }).access !== "object" ||
    (raw as { access: unknown }).access === null
  ) {
    console.warn(`schist: vault.yaml at ${aclPath} is missing the 'access' mapping; skipping local ACL check.`);
    return null;
  }

  // #160: identity-layer parity with cli/schist/acl.py:parse_vault_data.
  // Gates are short-circuit and evaluated in order; return null (fail-open) on
  // the first failure. This mirrors the participant-identity invariants the hub
  // enforces (participants present; names well-formed + unique; participants and
  // access keys are the same set). Participant ATTRIBUTES (type/transport/
  // default_scope/metadata) and grant CONTENT (read/write shape, scope syntax,
  // rate_limits) are NOT validated here — they remain hub-only, and a
  // vault.yaml that is identity-valid but attribute/content-invalid will still
  // produce a local grant the hub rejects (documented residual).
  const rawObj = raw as { participants?: unknown; access: Record<string, unknown> };

  // Gate 1: participants must be a non-empty array (acl.py:184-185).
  const rawParticipants = rawObj.participants;
  if (!Array.isArray(rawParticipants) || rawParticipants.length === 0) {
    console.warn(`schist: vault.yaml at ${aclPath} has no valid 'participants' list; skipping local ACL check.`);
    return null;
  }

  // Gate 2: every entry is a string or {name: <non-empty string matching NAME_RE>}
  // (acl.py:189-208). Short-circuit here so the participant-name set used by
  // gate 4 contains only valid names (a bad name must never reach gate 4).
  const participantNames = new Set<string>();
  for (const p of rawParticipants) {
    const name: unknown = typeof p === "string"
      ? p
      : (p && typeof p === "object" ? (p as { name?: unknown }).name : undefined);
    if (typeof name !== "string" || name.length === 0) {
      console.warn(`schist: vault.yaml at ${aclPath} has a participant with no usable name; skipping local ACL check.`);
      return null;
    }
    if (!NAME_RE.test(name)) {
      console.warn(`schist: vault.yaml at ${aclPath} has a participant name '${name}' that violates ${NAME_RE.source}; skipping local ACL check.`);
      return null;
    }
    // Gate 2b: reject YAML 1.1 bool/null tokens the hub's PyYAML coerces to a
    // non-string (js-yaml keeps them as strings, so they would pass otherwise).
    if (YAML11_RESERVED.has(name)) {
      console.warn(`schist: vault.yaml at ${aclPath} uses reserved YAML token '${name}' as a participant name (the hub parses it as a non-string); skipping local ACL check.`);
      return null;
    }
    // Gate 3: no duplicate participant names (acl.py:206-207).
    if (participantNames.has(name)) {
      console.warn(`schist: vault.yaml at ${aclPath} has a duplicate participant name '${name}'; skipping local ACL check.`);
      return null;
    }
    participantNames.add(name);
  }

  // Gate 4: set(participant names) == set(access keys) (acl.py:268 + :273).
  const accessKeys = Object.keys(rawObj.access);
  if (accessKeys.length !== participantNames.size || !accessKeys.every((k) => participantNames.has(k))) {
    console.warn(`schist: vault.yaml at ${aclPath} participants and access keys do not match; skipping local ACL check.`);
    return null;
  }

  const access: VaultAcl["access"] = {};
  for (const [identity, entry] of Object.entries(rawObj.access)) {
    if (entry && typeof entry === "object") {
      const e = entry as { read?: unknown; write?: unknown };
      access[identity] = {
        read: Array.isArray(e.read) ? e.read.map((v) => (v == null ? "" : String(v))) : [],
        write: Array.isArray(e.write) ? e.write.map((v) => (v == null ? "" : String(v))) : [],
      };
    }
  }
  return { access };
}
