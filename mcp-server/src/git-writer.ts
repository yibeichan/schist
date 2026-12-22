// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { execFile as execFileCb, spawn } from "child_process";
import { promisify } from "util";
import { Mutex, withTimeout } from "async-mutex";
import * as fs from "fs/promises";
import * as path from "path";
import { randomBytes } from "crypto";
import { load as yamlLoad } from "js-yaml";
import { withVaultLock, VaultLockTimeout, VaultLockFailed, type VaultLockHandle } from "./vault-lock.js";
import { decodeNoteBytes } from "./markdown-parser.js";

const execFile = promisify(execFileCb);
const WRITE_TIMEOUT_ERROR = Object.assign(
  new Error("Git write timed out after 10s — another write is in progress"),
  { error: "WRITE_TIMEOUT" }
);

/**
 * @internal — exported for test instrumentation only.
 *
 * Timer / graceful-shutdown note:
 * `withTimeout` from async-mutex creates a `setTimeout` internally only
 * while an `acquire()` call is waiting (i.e. the mutex is contended). The
 * timer is created inside the Promise executor and is always cleared via
 * `clearTimeout` before resolve/reject completes — confirmed by reading
 * async-mutex@0.5.x src (lib/withTimeout.js case 2/3). There is no
 * persistent background timer attached to the wrapper itself, so no
 * `.unref()` is needed and graceful shutdown is not affected.
 */
export const writeMutex = withTimeout(new Mutex(), 10000, WRITE_TIMEOUT_ERROR);

/**
 * How long one write waits for the cross-process vault write lock (#724) that
 * the CLI's sync and every other MCP server take on <vault>/.schist/write.lock.
 * Read per call so the env knob applies without a restart.
 */
export function vaultLockWaitMs(): number {
  const ms = Number(process.env.SCHIST_VAULT_LOCK_WAIT_MS);
  // Capped: Node clamps a timer of 2^31 ms or more (or Infinity) to 1 ms,
  // which would kill every helper at once.
  return Number.isFinite(ms) && ms > 0 ? Math.min(ms, MAX_VAULT_LOCK_WAIT_MS) : 10000;
}

const MAX_VAULT_LOCK_WAIT_MS = 600_000;

/**
 * Refuse to write while a rebase is unfinished (#724). A `sync pull` killed
 * mid-rebase leaves rebase-merge/ behind with HEAD detached; a write would
 * check out the branch and commit, and the next sync's `rebase --abort`
 * would then reset the branch to where the rebase started, taking the
 * write's commit off it after the tool reported success. Checked under the
 * vault lock, so the state is not another process's live rebase.
 */
async function assertNoUnfinishedRebase(vaultRoot: string): Promise<void> {
  for (const name of ["rebase-merge", "rebase-apply"]) {
    const rel = await git(vaultRoot, ["rev-parse", "--git-path", name]);
    try {
      await fs.access(path.resolve(vaultRoot, rel));
    } catch {
      continue;
    }
    throw {
      error: "SYNC_DIRTY",
      message:
        "The vault has an unfinished rebase, left by an interrupted `sync pull`, so nothing " +
        "was written: a write now would be undone when that rebase is cleared. Run " +
        "`sync_retry` (or `schist sync pull` in the vault), which clears it, then retry.",
    };
  }
}

/**
 * A commit that finished after the lock was lost (the helper died or its
 * max-hold expired mid-commit) is on the branch, but another writer may have
 * run alongside it, so the result says so.
 */
function withLockLossWarning<T>(result: T, vlock: VaultLockHandle): T {
  if (result === null || typeof result !== "object" || (result as { committed?: unknown }).committed !== true) {
    return result;
  }
  try {
    vlock.assertStillHeld();
    return result;
  } catch (e) {
    const why = (e as { message?: string }).message ?? String(e);
    const warning = `committed, but ${why} before the commit finished, so another writer may have ` +
      "run at the same time; check sync_status";
    const prior = (result as { commitWarning?: string }).commitWarning;
    return { ...result, commitWarning: prior ? `${prior}; ${warning}` : warning };
  }
}

/**
 * Run fn under the vault write lock. Taken after writeMutex, never the other
 * way round, and never held while spawning `schist sync …` (which takes the
 * same lock and would wait on us). A busy lock surfaces as WRITE_TIMEOUT, the
 * same retryable code as a busy writeMutex, naming the holder.
 */
async function underVaultLock<T>(vaultRoot: string, fn: (vlock: VaultLockHandle) => Promise<T>): Promise<T> {
  const waitMs = vaultLockWaitMs();
  try {
    return await withVaultLock(vaultRoot, waitMs, async (vlock) => {
      await assertNoUnfinishedRebase(vaultRoot);
      return withLockLossWarning(await fn(vlock), vlock);
    });
  } catch (e) {
    if (e instanceof VaultLockTimeout) {
      const why = e.reported
        ? `held by ${e.holder}`
        : "and the lock helper did not report in time (the lock may be busy, or the helper slow to start; a cold cache or slow mount can cause the latter)";
      throw Object.assign(
        new Error(`Git write timed out after ${waitMs / 1000}s waiting for the vault write lock, ${why}; retry the write`),
        { error: "WRITE_TIMEOUT" },
      );
    }
    if (e instanceof VaultLockFailed) {
      throw Object.assign(
        new Error(`${e.message}; nothing was written. Writing without the lock could interleave with ` +
          "another schist process, so the write was refused. Check that the vault's filesystem supports " +
          "locking and that `schist lock hold` runs, then retry."),
        { error: "IO_ERROR" },
      );
    }
    throw e;
  }
}

// Fast local git ops (checkout/add/diff/rev-parse) should never take long;
// `git commit` fires the synchronous post-commit hook (schist-ingest), so it
// needs a much larger ceiling. Without a timeout a stalled ingest wedges the
// held write mutex forever, and every subsequent write returns WRITE_TIMEOUT
// while the root call never resolves (#257). Both are env-overridable.
const GIT_OP_TIMEOUT_MS = Number(process.env.SCHIST_GIT_OP_TIMEOUT_MS) || 30000;
const GIT_COMMIT_TIMEOUT_MS = Number(process.env.SCHIST_GIT_COMMIT_TIMEOUT_MS) || 120000;

function isGitTimeout(e: unknown): boolean {
  return e !== null && typeof e === "object" && (e as { error?: unknown }).error === "GIT_TIMEOUT";
}

/**
 * How long one write may wait in total for another process's
 * `.git/index.lock` (#719). Manual Git operations may take the index lock
 * while this writer stages or commits. Git holds that lock for one
 * command at a time (the commit's window is its pre-commit hook plus the
 * index write), so a short wait clears it. The allowance is per write, shared
 * by all of its git calls, so a write never sleeps more than this while a
 * queued sibling spends writeMutex's 10s acquire timeout waiting on it. A
 * stale lock from a crashed git costs one write this much, then fails.
 */
const INDEX_LOCK_WAIT_BUDGET_MS = 3100;
const INDEX_LOCK_FIRST_DELAY_MS = 100;

/** One write's allowance for waiting on the index lock. */
class IndexLockWait {
  private sleptMs = 0;

  constructor(private readonly budgetMs: number = INDEX_LOCK_WAIT_BUDGET_MS) {}

  /**
   * Sleeps before retry number `attempt` (0-based, per git call: the delay
   * doubles from 100ms) and returns true, or returns false at once when the
   * allowance is spent.
   */
  async beforeRetry(attempt: number): Promise<boolean> {
    const delay = Math.min(INDEX_LOCK_FIRST_DELAY_MS * 2 ** attempt, this.budgetMs - this.sleptMs);
    if (delay <= 0) return false;
    this.sleptMs += delay;
    await sleep(delay);
    return true;
  }
}

/**
 * A git failure caused by a live `index.lock`. git's sentence is localized,
 * but the lock's path is printed verbatim in every locale, so match on that.
 */
function isIndexLockContention(e: unknown): boolean {
  const stderr = e !== null && typeof e === "object" ? (e as { stderr?: unknown }).stderr : undefined;
  return typeof stderr === "string" && stderr.includes("index.lock");
}

const sleep = (ms: number): Promise<void> => new Promise((resolve) => setTimeout(resolve, ms));

/** git(), retried while another process holds the index lock. */
async function gitWaitingForIndexLock(vaultRoot: string, args: string[], wait: IndexLockWait): Promise<string> {
  for (let attempt = 0; ; attempt++) {
    try {
      return await git(vaultRoot, args);
    } catch (e) {
      if (!isIndexLockContention(e) || !(await wait.beforeRetry(attempt))) throw e;
    }
  }
}

/**
 * `--end-of-options` (which stops git parsing later args as flags) was only
 * added in git 2.24. On an HPC login node the user lands on a different host
 * each session with whatever git module happens to be loaded — possibly an
 * ancient system git — and `git checkout` is STRICT about unknown options, so
 * an unconditional `--end-of-options` would break EVERY write with a cryptic
 * "unknown option 'end-of-options'". We therefore gate the flag on the
 * runtime git version and treat any parse failure / unknown version as OLD
 * (omit the flag) — the safe default.
 *
 * The flag is only ever belt-and-suspenders: the guards that actually prevent
 * option injection work on every git version and stay UNCONDITIONAL —
 * `assertValidWriteBranch` (full-ref check-ref-format + leading-dash reject)
 * rejects option-like branch names, and the trailing `--` pathspec separator
 * (universal, ancient) is kept on the checkout/add/rm calls. So on old git we
 * degrade to "validation + trailing `--`"; on git ≥2.24 we keep the full
 * hardening.
 */
export function parseGitMajorMinor(versionOutput: string): [number, number] | null {
  // e.g. "git version 2.50.1 (Apple Git-155)" → [2, 50]
  const m = /(\d+)\.(\d+)/.exec(versionOutput);
  if (!m) return null;
  return [Number(m[1]), Number(m[2])];
}

// undefined = not yet detected; null = detected-but-unknown (treated as old).
let gitVersionCache: [number, number] | null | undefined = undefined;

/** Detect the runtime git major.minor once and cache it for the process. */
async function getGitMajorMinor(): Promise<[number, number] | null> {
  if (gitVersionCache !== undefined) return gitVersionCache;
  try {
    const { stdout } = await execFile("git", ["--version"], { timeout: GIT_OP_TIMEOUT_MS });
    gitVersionCache = parseGitMajorMinor(stdout);
  } catch {
    gitVersionCache = null; // git --version failed → assume old, omit the flag
  }
  return gitVersionCache;
}

/**
 * `["--end-of-options"]` when the runtime git is ≥2.24, otherwise `[]`.
 * Spread into git argv immediately before the branch-name operand.
 */
export async function endOfOptionsArgs(): Promise<string[]> {
  const v = await getGitMajorMinor();
  if (!v) return [];
  const [maj, min] = v;
  return maj > 2 || (maj === 2 && min >= 24) ? ["--end-of-options"] : [];
}

/** @internal — test-only: force or reset the cached git version. */
export function __setGitVersionCacheForTesting(v: [number, number] | null | undefined): void {
  gitVersionCache = v;
}

async function git(vaultRoot: string, args: string[], timeoutMs: number = GIT_OP_TIMEOUT_MS): Promise<string> {
  return await new Promise<string>((resolve, reject) => {
    // detached:true puts git in its own process group so a timeout can kill
    // the WHOLE group. `git commit` runs the post-commit hook (sh →
    // schist-ingest) as children; execFile's built-in timeout only SIGTERMs
    // the git pid, leaving the hook chain orphaned and still churning after
    // the caller was told the operation timed out (#336). Mirrors tools.ts
    // runCommand's kill strategy.
    const child = spawn("git", args, {
      cwd: vaultRoot,
      detached: true,
      stdio: ["ignore", "pipe", "pipe"],
    });
    let stdout = "";
    let stderr = "";
    let settled = false;
    const finish = (fn: () => void): void => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      fn();
    };
    const killGroup = (sig: NodeJS.Signals): void => {
      if (child.pid === undefined) return;
      try {
        process.kill(-child.pid, sig);
      } catch {
        /* group already gone */
      }
    };
    const timer = setTimeout(() => {
      killGroup("SIGTERM");
      // Escalate in case the hook traps/ignores SIGTERM. unref'd so a dead
      // group doesn't hold the event loop open.
      setTimeout(() => killGroup("SIGKILL"), 500).unref();
      // Typed, actionable error instead of a raw "Command failed" so the
      // caller can distinguish a hang from a git error.
      finish(() =>
        reject(
          Object.assign(
            new Error(
              `git ${args[0]} timed out after ${timeoutMs}ms — the post-commit hook / schist-ingest may be stalled`,
            ),
            { error: "GIT_TIMEOUT" },
          ),
        ),
      );
    }, timeoutMs);
    child.stdout?.on("data", (chunk: Buffer) => {
      stdout += chunk.toString("utf-8");
    });
    child.stderr?.on("data", (chunk: Buffer) => {
      stderr += chunk.toString("utf-8");
    });
    child.on("error", (err) => finish(() => reject(err)));
    child.on("close", (code, signal) => {
      if (code === 0) {
        finish(() => resolve(stdout.trim()));
      } else {
        finish(() =>
          reject(
            Object.assign(
              new Error(`Command failed: git ${args.join(" ")}\n${stderr}`),
              { code, signal, stderr },
            ),
          ),
        );
      }
    });
  });
}

async function getWriteBranch(vaultRoot: string): Promise<string> {
  const configPath = path.join(vaultRoot, "schist.yaml");
  let content: string;
  try {
    content = await fs.readFile(configPath, "utf-8");
  } catch {
    return "drafts"; // no schist.yaml — expected for bare test vaults
  }
  try {
    // Real YAML parse, not a regex: a trailing inline comment on the
    // write_branch line made the old regex miss and silently fall back to
    // "drafts", diverging from loadVaultConfig's js-yaml result (#277).
    const raw = yamlLoad(content) as Record<string, unknown> | null;
    const v = raw?.write_branch;
    if (typeof v === "string" && v.trim()) return v.trim();
    if (v !== undefined && v !== null) {
      // Same fallback loadVaultConfig's getString applies, but writes landing
      // on an unexpected branch must not be silent — that's the #277 failure
      // mode. stderr is safe for a stdio MCP server.
      console.error(
        `schist: write_branch in schist.yaml is not a string (${JSON.stringify(v)}) — writing to "drafts"`,
      );
    }
    return "drafts";
  } catch (e) {
    console.error(
      `schist: cannot parse schist.yaml — writing to "drafts": ${e instanceof Error ? e.message : String(e)}`,
    );
    return "drafts";
  }
}

/**
 * write_branch flows from schist.yaml straight into git argv (#331). An
 * option-like value such as "-f" passed the old ensureBranch (`git branch -f`
 * with no name just lists branches, exit 0) and then `git checkout -f`
 * force-checkouts the CURRENT branch, silently discarding uncommitted vault
 * edits. Validate with git's own rules before the value is ever used, and
 * fail loudly naming the bad value — a misconfigured write_branch must never
 * degrade into "write somewhere else".
 */
async function assertValidWriteBranch(vaultRoot: string, branch: string): Promise<void> {
  const invalid = {
    error: "VALIDATION_ERROR",
    message: `write_branch ${JSON.stringify(branch)} in schist.yaml is not a valid git branch name — fix write_branch before retrying this write`,
  };
  // Fast-reject option-like values ourselves; belt for the case where a git
  // version parses the value below as a flag instead of a branch name.
  if (branch.startsWith("-")) throw invalid;
  // Ref-namespace prefixes are lexically valid branch names but resolve
  // through git's ref DWIM to OTHER refs when those exist: "refs/heads/foo",
  // "heads/foo", "tags/v1", "remotes/origin/main" all make the later
  // checkout detach HEAD onto the DWIM target while the write still reports
  // committed:true — the next checkout then strands that commit reflog-only
  // (#381). Nobody means a literal branch named "refs/heads/foo"; reject the
  // whole namespace-shaped class. assertAttachedToWriteBranch is the
  // behavioral backstop for DWIM forms no blocklist anticipates.
  const first = branch.split("/", 1)[0];
  if (first === "refs" || first === "heads" || first === "tags" || first === "remotes") {
    throw invalid;
  }
  // "HEAD" and "@" are LEXICALLY valid as refs/heads/<x> below but are not
  // branch names: both rev-parse to the current branch, so ensureBranch's
  // checkout becomes an attached no-op and the note silently commits to
  // whatever branch is checked out — the exact "write somewhere else"
  // degradation this function exists to prevent. git's own --branch mode
  // (strbuf_check_branch_ref) special-cases HEAD beyond the full-ref rules
  // for the same reason; mirror it, and close the "@" alias hole the old
  // form left open. Verified end-to-end in git-writer-hardening.test.ts.
  if (branch === "HEAD" || branch === "@") throw invalid;
  // Validate the FULL ref form, not `--branch <name>` (#370):
  //  - `--branch` needs git ≥1.8.2; on the older gits common on HPC login
  //    nodes it exits non-zero ("unknown option") and the catch below turned
  //    EVERY write into a VALIDATION_ERROR blaming a perfectly valid
  //    write_branch. The full-ref form is original git syntax. The same
  //    old-git concern is why --end-of-options is version-gated
  //    (endOfOptionsArgs), and this path must not quietly require a NEWER
  //    git than that gated one.
  //  - `--branch` also NORMALIZES: `@{-1}` resolves to the previously
  //    checked-out branch and validates THAT, so a dynamic ref sneaks
  //    through as a write_branch value and rev-parses to whatever branch
  //    happens to be in reflog history. The full-ref form rejects `@{`
  //    outright (check-ref-format rule 8) — write_branch must be a literal
  //    branch name.
  try {
    await git(vaultRoot, ["check-ref-format", `refs/heads/${branch}`]);
  } catch (e) {
    if (isGitTimeout(e)) throw e;
    throw invalid;
  }
}

async function ensureBranch(vaultRoot: string, branch: string): Promise<void> {
  await assertValidWriteBranch(vaultRoot, branch);
  // --end-of-options (git ≥2.24 only, see endOfOptionsArgs): even if validation
  // were ever bypassed, an option-like name can only be read as a branch name,
  // never as a flag (#331).
  const eoo = await endOfOptionsArgs();
  try {
    // Full-ref form, no DWIM (#381): bare `rev-parse --verify <branch>`
    // resolves through the ref search order, so an existing TAG of the same
    // name (write_branch "v1", tag v1) satisfied the check, no local branch
    // was created, and the later checkout detached onto the tag. Only an
    // actual local branch may skip creation.
    await git(vaultRoot, ["rev-parse", "--verify", ...eoo, `refs/heads/${branch}`]);
  } catch (e) {
    // A hung rev-parse is not "branch missing" — don't try to create on it.
    if (isGitTimeout(e)) throw e;
    await git(vaultRoot, ["branch", ...eoo, branch]);
  }
}

/**
 * Post-checkout backstop for #381: whatever form slipped past validation and
 * however `git checkout <branch>` DWIM-resolved it, refuse to write unless
 * HEAD is attached to exactly refs/heads/<branch>. A detached HEAD here means
 * the commit would land on no branch and become reflog-only garbage after the
 * next checkout — silent data loss reported as committed:true.
 */
async function assertAttachedToWriteBranch(vaultRoot: string, branch: string): Promise<void> {
  let ref: string;
  try {
    // --quiet: detached HEAD exits 1 without noise; we map it below.
    ref = await git(vaultRoot, ["symbolic-ref", "--quiet", "HEAD"]);
  } catch (e) {
    if (isGitTimeout(e)) throw e;
    ref = "";
  }
  if (ref !== `refs/heads/${branch}`) {
    throw {
      error: "VALIDATION_ERROR",
      message:
        `write_branch ${JSON.stringify(branch)} in schist.yaml resolved to ` +
        `${ref === "" ? "a detached HEAD" : JSON.stringify(ref)} instead of ` +
        `"refs/heads/${branch}" — refusing to write (the commit would not land ` +
        `on the write branch). Fix write_branch before retrying this write`,
    };
  }
}

function assertPathSafe(vaultRoot: string, relPath: string): void {
  const absVaultRoot = path.resolve(vaultRoot);
  const absPath = path.resolve(vaultRoot, relPath);
  if (!absPath.startsWith(absVaultRoot + path.sep) && absPath !== absVaultRoot) {
    throw { error: "PATH_TRAVERSAL", message: "Write path is outside vault root" };
  }
}

/**
 * True when `realTarget` lies in git's or schist's own directory below
 * `realRoot`, in any case. Those hold configuration and credentials, not notes.
 * Both arguments are resolved paths, so a vault that itself sits under such a
 * name is unaffected.
 */
export function inReservedDir(realRoot: string, realTarget: string): boolean {
  return path.relative(realRoot, realTarget).split(path.sep)
    .some((segment) => [".git", ".schist"].includes(segment.toLowerCase()));
}

function refuseReservedDir(realRoot: string, realTarget: string): void {
  if (inReservedDir(realRoot, realTarget)) {
    throw { error: "PATH_TRAVERSAL", message: "Write path resolves into .git or .schist (symlink?)" };
  }
}

/**
 * Symlink-aware containment guard, run INSIDE the write lock AFTER the write
 * branch is checked out — the only point where the on-disk bytes at `relPath`
 * match what we're about to write to. A lexical / pre-checkout realpath check
 * (e.g. tools.ts:resolvesInsideVault) can be defeated by branch skew: a regular
 * file on the current branch, a symlink at the same path on the write branch.
 *
 * Guards two escape shapes that a plain `realpath(file)` would miss:
 *  - a symlinked ANCESTOR dir pointing outside the vault (caught via the parent
 *    realpath), and
 *  - the note path itself being a symlink — including one whose target does not
 *    yet exist, which `fs.writeFile` would happily CREATE outside the vault
 *    (caught via lstat, before any read/write follows the link).
 * The vault root may itself be a symlink (env vars often point at one), so both
 * sides are realpath-resolved. New-file writes (lstat ENOENT) are allowed. #119.
 */
/**
 * Pre-mkdir containment guard (#335). withWriteLock must mkdir the note's
 * parent chain BEFORE assertResolvesInside can run (that guard realpaths the
 * parent, which has to exist) — but `fs.mkdir(..., { recursive: true })`
 * FOLLOWS symlinks, so with a symlinked ancestor (`notes` → /outside) and a
 * write to `notes/sub/n.md` the mkdir created `/outside/sub` before the
 * post-mkdir guard ever rejected the write. Walk up from the target dir to
 * the deepest EXISTING ancestor, realpath it, and require it to resolve
 * inside the vault root; only then is the recursive mkdir safe. (A dangling
 * symlink ancestor needs no extra handling: realpath skips it as
 * non-existing, and the recursive mkdir itself then fails with ENOTDIR
 * without creating anything — verified on node 20.)
 */
async function assertExistingAncestryInside(vaultRoot: string, absDir: string): Promise<void> {
  const realRoot = await fs.realpath(vaultRoot);
  let probe = absDir;
  for (;;) {
    let real: string;
    try {
      real = await fs.realpath(probe);
    } catch {
      const parent = path.dirname(probe);
      if (parent === probe) {
        // Ran out of ancestors without resolving one — containment can't be
        // proven, so refuse. Unreachable in practice: assertPathSafe already
        // pinned absDir lexically inside vaultRoot, which exists.
        throw { error: "PATH_TRAVERSAL", message: "Cannot resolve any existing ancestor of the write path" };
      }
      probe = parent;
      continue;
    }
    if (real !== realRoot && !real.startsWith(realRoot + path.sep)) {
      throw { error: "PATH_TRAVERSAL", message: "Write path ancestor resolves outside vault root (symlinked dir?)" };
    }
    refuseReservedDir(realRoot, real);
    return;
  }
}

async function assertResolvesInside(vaultRoot: string, relPath: string): Promise<void> {
  const realRoot = await fs.realpath(vaultRoot);
  const absPath = path.resolve(vaultRoot, relPath);
  const realParent = await fs.realpath(path.dirname(absPath));
  if (realParent !== realRoot && !realParent.startsWith(realRoot + path.sep)) {
    throw { error: "PATH_TRAVERSAL", message: "Write path resolves outside vault root (symlinked dir?)" };
  }
  refuseReservedDir(realRoot, path.join(realParent, path.basename(absPath)));
  try {
    const st = await fs.lstat(absPath);
    if (st.isSymbolicLink()) {
      throw { error: "PATH_TRAVERSAL", message: "Note path is a symlink; refusing to write through it" };
    }
  } catch (e) {
    // Rethrow our own ToolError; ENOENT just means a brand-new file — allowed.
    if (e !== null && typeof e === "object" && "error" in e) throw e;
  }
}

export type WriteResult = {
  path: string;
  /**
   * The HEAD sha after this call. When `committed: true`, this is the sha of
   * the new commit. When `committed: false` (the dedup path), this is the
   * current HEAD sha — which may match a sha returned by an earlier call that
   * wrote identical content. Callers must not assume the sha is unique per
   * call.
   */
  commitSha: string;
  committed: boolean;
  /**
   * Present when the commit LANDED but `git commit` was killed by
   * GIT_COMMIT_TIMEOUT_MS while the synchronous post-commit hook
   * (schist-ingest) was still running (#336). The write itself succeeded —
   * only the index refresh may lag or need a re-ingest.
   */
  commitWarning?: string;
};

/**
 * Normalize a caller-supplied title for use inside a git commit message.
 *
 * Strips CR/LF (newlines would produce multi-paragraph commits and a leading
 * `#` line could be stripped by `commit.cleanup`), collapses whitespace, and
 * truncates to keep `git log --oneline` readable. The title is interpolated
 * into the message, never passed through a shell — `execFile` keeps us safe
 * from meta-character injection independently of this normalization.
 */
function sanitizeCommitTitle(title: string): string {
  const collapsed = title.replace(/[\r\n]+/g, " ").replace(/\s+/g, " ").trim();
  return collapsed.length > 200 ? collapsed.slice(0, 197) + "..." : collapsed;
}

async function assertCleanWritePaths(vaultRoot: string, paths: string[]): Promise<void> {
  const status = await git(vaultRoot, ["--no-optional-locks", "--literal-pathspecs", "status", "--porcelain=v1",
    "--untracked-files=all", "--ignored=matching", "--", ...paths]);
  if (status) throw { error: "DIRTY_WRITE_PATH", message: "Commit or set aside edits to the requested path before writing: " + status };
  // Git status intentionally omits worktree differences for flagged entries.
  const entries = await git(vaultRoot, ["--literal-pathspecs", "ls-files", "-v", "-z", "--", ...paths]);
  for (const entry of entries.split("\0")) {
    if (/^[a-zS] /.test(entry)) {
      throw { error: "DIRTY_WRITE_PATH", message: "Clear assume-unchanged or skip-worktree before writing " + entry.slice(2) };
    }
  }
}

/**
 * Acquires the write mutex, checks out the write branch, runs fn(absPath),
 * then stages + commits relPath. Shared by writeNote and appendToNote to
 * eliminate duplicated mutex/git boilerplate.
 *
 * Dedup: after staging, if the working tree shows no change against HEAD for
 * relPath, the commit is skipped and `committed: false` is returned with the
 * current HEAD sha. This prevents the "MCP write tool over-commits" pattern
 * (issue #104) where re-emitting identical content produced empty-message
 * churn in the vault history.
 */
async function withWriteLock(
  vaultRoot: string,
  relPath: string,
  commitMessage: string | (() => string),
  fn: (absPath: string) => Promise<void>
): Promise<WriteResult> {
  const release = await writeMutex.acquire();
  try {
    return await underVaultLock(vaultRoot, async (vlock) => {
      const lockWait = new IndexLockWait();
      const branch = await getWriteBranch(vaultRoot);
      await ensureBranch(vaultRoot, branch);
      // Trailing "--": force the branch reading even if a file shares the name
      // (universal, ancient). NO --end-of-options here (#444): `git checkout` only
      // learned to honor that flag after 2.43 (fails on ≤2.43, works on ≥2.49) —
      // unlike rev-parse/branch, which honor it since 2.24. endOfOptionsArgs()
      // gates on ≥2.24, so on git in [2.24, ~2.44) the flag reached checkout,
      // which read it as an operand and rejected the command with "only one
      // reference expected, 2 given" — breaking EVERY write (the common HPC git
      // 2.43.x is in that window). The real option-injection defense is
      // assertValidWriteBranch (full check-ref-format + leading-dash reject),
      // unconditional and version-independent, so the flag is safe to drop here.
      await gitWaitingForIndexLock(vaultRoot, ["checkout", branch, "--"], lockWait);
      await assertAttachedToWriteBranch(vaultRoot, branch);

      const absPath = path.resolve(vaultRoot, relPath);
      // Containment check on the deepest EXISTING ancestor BEFORE mkdir — the
      // recursive mkdir follows symlinked ancestors and would otherwise create
      // real directories outside the vault for a write that the post-mkdir
      // guard below is about to reject (#335).
      await assertExistingAncestryInside(vaultRoot, path.dirname(absPath));
      await fs.mkdir(path.dirname(absPath), { recursive: true });
      // Authoritative symlink/containment guard, post-checkout — the only point
      // where on-disk symlink state matches the write branch (see
      // assertResolvesInside). Lives HERE, not in each caller's fn, so every
      // writer routed through withWriteLock is covered; writeNote and
      // appendToNote skipped it when it lived only in updateNote's fn (#323).
      // Must run AFTER the mkdir above: the guard realpaths the parent dir,
      // which may not exist yet for a brand-new subdirectory.
      await assertResolvesInside(vaultRoot, relPath);
      // Nothing is written yet, so a lost lock propagates as is.
      vlock.assertStillHeld();
      await assertCleanWritePaths(vaultRoot, [relPath]);
      await fn(absPath);

      // Before staging, for landedViaConcurrentCommit below.
      const headBeforeStage = await headOrNull(vaultRoot);
      try {
        await gitWaitingForIndexLock(vaultRoot, ["--literal-pathspecs", "add", "--", relPath], lockWait);
      } catch (e) {
        throw writtenButUncommitted(relPath, e);
      }

      // Dedup: skip commit if staged content matches HEAD. `git diff --cached
      // --quiet` exits 0 when there is no staged diff, 1 when there is. execFile
      // throws on non-zero exit, so we catch the "has diff" branch.
      let hasChanges = false;
      try {
        await execFile("git", ["--literal-pathspecs", "diff", "--cached", "--quiet", "--", relPath], { cwd: vaultRoot, timeout: GIT_OP_TIMEOUT_MS });
      } catch (e: unknown) {
        // `git diff --cached --quiet` exits 1 when there IS a staged diff, which
        // execFile reports as a throw — that's the normal "has changes" path. A
        // timeout also throws (killed=true); don't silently treat a hung diff as
        // "has changes" — surface it so the write fails loudly rather than
        // committing on a bad signal.
        if (e !== null && typeof e === "object" && (e as { killed?: boolean }).killed) {
          throw Object.assign(
            new Error(`git diff timed out after ${GIT_OP_TIMEOUT_MS}ms`),
            { error: "GIT_TIMEOUT" },
          );
        }
        hasChanges = true;
      }
      if (!hasChanges) {
        const sha = await git(vaultRoot, ["rev-parse", "HEAD"]);
        return { path: relPath, commitSha: sha, committed: false };
      }

      // NEVER --no-verify — hard coded out. Larger timeout: commit runs the
      // synchronous post-commit ingest hook.
      //
      // git updates the ref BEFORE running post-commit, so a timeout that fires
      // during a slow hook kills a commit that already LANDED; reporting that
      // as GIT_TIMEOUT tells the caller the write failed when it's on the
      // branch (#336). commitWaitingForIndexLock records HEAD before the
      // attempt that timed out; re-check it.
      const staged = await stagedEntries(vaultRoot, [relPath]);
      let msg: string;
      try {
        msg = typeof commitMessage === "function" ? commitMessage() : commitMessage;
        vlock.assertStillHeld();
      } catch (e) {
        throw writtenButUncommitted(relPath, e);
      }
      let commitWarning: string | undefined;
      try {
        const outcome = await commitWaitingForIndexLock(vaultRoot, msg, [relPath], headBeforeStage, staged, lockWait);
        if (outcome === "landed") {
          const sha = await git(vaultRoot, ["rev-parse", "HEAD"]);
          return { path: relPath, commitSha: sha, committed: true, commitWarning: CONCURRENT_COMMIT_WARNING };
        }
      } catch (e) {
        if (!isGitTimeout(e)) throw writtenButUncommitted(relPath, e);
        let headNow: string | null = null;
        try {
          headNow = await git(vaultRoot, ["rev-parse", "HEAD"]);
        } catch {
          // Still unborn / unreadable — treat as "commit did not land".
        }
        // A rev-parse FAILURE here (headNow === null) is deliberately treated as
        // "did not land" — the conservative direction: we rethrow GIT_TIMEOUT
        // rather than claim success we can't confirm. The false-negative (commit
        // actually landed but HEAD was momentarily unreadable) is harmless for
        // writeNote: a retry re-stages identical content and withWriteLock's
        // dedup path returns committed:false without churning history.
        // An unborn branch before the attempt (null): any resolvable HEAD now
        // means the commit landed.
        if (headNow === null || headNow === headBeforeTimedOutAttempt(e)) throw e;
        commitWarning =
          "committed; post-commit ingest still running or timed out — the index may lag this write until the next ingest";
      }
      const sha = await git(vaultRoot, ["rev-parse", "HEAD"]);
      return {
        path: relPath,
        commitSha: sha,
        committed: true,
        ...(commitWarning !== undefined ? { commitWarning } : {}),
      };
    });
  } finally {
    release();
  }
}

/** HEAD sha, or null for an unborn branch / unreadable HEAD. */
async function headOrNull(vaultRoot: string): Promise<string | null> {
  try {
    return await git(vaultRoot, ["rev-parse", "HEAD"]);
  } catch {
    return null;
  }
}

/** `mode sha` per path from a NUL-terminated ls-files -s / ls-tree listing. */
async function entriesFrom(vaultRoot: string, args: string[], shaField: number): Promise<Map<string, string>> {
  const out = await git(vaultRoot, ["--literal-pathspecs", ...args]);
  const entries = new Map<string, string>();
  for (const rec of out.split("\0")) {
    if (!rec) continue;
    const tab = rec.indexOf("\t");
    const fields = tab < 0 ? [] : rec.slice(0, tab).split(" ");
    // Not the listing we asked for: unknown, never "landed".
    if (fields.length < 3) throw new Error(`unexpected git listing record: ${rec}`);
    entries.set(rec.slice(tab + 1), `${fields[0]} ${fields[shaField]}`);
  }
  return entries;
}

/**
 * What each path is staged as; a path absent from the index is a staged
 * deletion. null when the index can't be listed — then a failed commit is
 * simply reported as failed, as before; this snapshot never fails a write.
 */
async function stagedEntries(vaultRoot: string, paths: string[]): Promise<Map<string, string | null> | null> {
  try {
    const idx = await entriesFrom(vaultRoot, ["ls-files", "-s", "-z", "--", ...paths], 1);
    return new Map(paths.map((p) => [p, idx.get(p) ?? null]));
  } catch {
    return null;
  }
}

/**
 * Did another writer already commit exactly what we staged? Mirrors
 * `landed_via_concurrent_commit` in cli/schist/git_ops.py — keep the rule in
 * step. Every schist writer now holds the vault write lock (#724), so this
 * only fires when that lock was unavailable (an old or missing CLI, which
 * falls back to in-process serialization) or when a git command outside
 * schist commits concurrently. Both sides end in a plain `git commit` that
 * commits everything staged, so such a writer can sweep our staged note into
 * its commit and leave ours with nothing to commit — on a write that is
 * already on the branch. Decided by repo state, not git's
 * localized message: HEAD moved since `headBeforeStage`, and every path sits
 * in HEAD with the exact mode+blob we staged (absent, for a staged deletion).
 * HEAD moving alone is not enough — a concurrent autostashing pull moves HEAD
 * too, with our content in a stash rather than a commit.
 */
async function landedViaConcurrentCommit(
  vaultRoot: string,
  headBeforeStage: string | null,
  staged: Map<string, string | null> | null,
): Promise<boolean> {
  if (staged === null) return false;
  const headNow = await headOrNull(vaultRoot);
  if (headNow === null || headNow === headBeforeStage) return false;
  let inHead: Map<string, string>;
  try {
    inHead = await entriesFrom(vaultRoot, ["ls-tree", "-z", "HEAD", "--", ...staged.keys()], 2);
  } catch {
    return false;
  }
  for (const [p, expected] of staged) {
    if ((inHead.get(p) ?? null) !== expected) return false;
  }
  return true;
}

const CONCURRENT_COMMIT_WARNING =
  "committed by a concurrent sync commit — the content is on the branch, under that commit's message";

/**
 * `git commit -m message`, retried while another process holds the index lock
 * (#719). "landed" when a concurrent commit already carries what we staged —
 * checked after every failure, because the lock holder is usually a
 * `schist sync push` whose commit sweeps our staged paths while we wait.
 * Throws the last failure otherwise. A GIT_TIMEOUT is thrown at once,
 * carrying the HEAD read just before that attempt (headBeforeTimedOutAttempt)
 * for the caller's landed-before-the-hook check: HEAD can move between
 * attempts without our content, so a value read before the first attempt
 * would misreport a timed-out retry as committed.
 */
async function commitWaitingForIndexLock(
  vaultRoot: string,
  message: string,
  paths: string[],
  headBeforeStage: string | null,
  staged: Map<string, string | null> | null,
  wait: IndexLockWait,
): Promise<"committed" | "landed"> {
  for (let attempt = 0; ; attempt++) {
    const headBeforeAttempt = await headOrNull(vaultRoot);
    try {
      await git(vaultRoot, ["--literal-pathspecs", "commit", "--only", "-m", message, "--", ...paths], GIT_COMMIT_TIMEOUT_MS);
      return "committed";
    } catch (e) {
      if (isGitTimeout(e)) throw Object.assign(e as object, { headBeforeAttempt });
      if (await landedViaConcurrentCommit(vaultRoot, headBeforeStage, staged)) return "landed";
      if (!isIndexLockContention(e) || !(await wait.beforeRetry(attempt))) throw e;
    }
  }
}

/** HEAD before the commit attempt that timed out; null for an unborn branch. */
function headBeforeTimedOutAttempt(e: unknown): string | null {
  const head = e !== null && typeof e === "object" ? (e as { headBeforeAttempt?: unknown }).headBeforeAttempt : null;
  return typeof head === "string" ? head : null;
}

/** A thrown value's message: an Error's, a plain `{ error, message }` ToolError's, or its string form. */
function errorText(x: unknown): string {
  if (x instanceof Error) return x.message;
  if (x !== null && typeof x === "object" && typeof (x as { message?: unknown }).message === "string") {
    return (x as { message: string }).message;
  }
  return String(x);
}

/**
 * A delete that failed and could not be rolled back: the deletion (and any
 * connection repairs) may still be staged, and a later commit or sync would
 * land them. Distinct from a plain failure so the caller checks the vault
 * instead of assuming nothing changed.
 */
function deleteLeftStaged(paths: string[], cause: unknown, restoreErr: unknown): Error {
  const msg = (x: unknown): string => errorText(x).trim();
  return Object.assign(
    new Error(
      `delete of ${paths[0]} failed (${msg(cause)}), and rolling it back also failed (${msg(restoreErr)}).\n` +
        "The deletion may still be staged, and a later commit or sync may include it. Check the vault " +
        "(`git status`) before retrying.",
    ),
    { error: "GIT_DELETE_LEFT_STAGED", details: { paths } },
  );
}

/**
 * A write whose file is on disk but whose stage or commit failed. A plain
 * GIT_ERROR read as "nothing was written", and a caller that retried created
 * a duplicate note once the next commit or sync swept the first copy in
 * (#719). The file is deliberately left in place: when the commit lost the
 * index lock, the holder may already have our blob in the commit it is
 * writing, so unlinking could not make "not written" true.
 */
function writtenButUncommitted(relPath: string, cause: unknown): Error {
  const detail = errorText(cause);
  const stderr = cause !== null && typeof cause === "object" ? (cause as { stderr?: unknown }).stderr : undefined;
  return Object.assign(
    new Error(
      `${relPath} was written to disk, but committing it failed: ${detail.trim()}\n` +
        "The file is on disk and a later commit or sync may include it. Check the vault " +
        "before retrying: a retry can create a duplicate note.",
    ),
    {
      error: "GIT_COMMIT_FAILED_FILE_WRITTEN",
      details: { path: relPath, ...(typeof stderr === "string" ? { stderr } : {}) },
    },
  );
}

/**
 * Commit-message attribution: `— by {owner}` when `owner` is provided (the
 * normal MCP path, since tools.ts requires identity per #63), otherwise
 * `— via MCP` for callers that haven't been wired through the identity
 * gate yet. Newlines and excessive whitespace in the owner are stripped
 * for the same reason as commit titles — the value flows into a single
 * git `-m` line via execFile, so meta-character injection isn't possible,
 * but linebreaks would still produce multi-paragraph commits.
 */
function attribution(owner: string | undefined): string {
  if (!owner) return "via MCP";
  const cleaned = owner.replace(/[\r\n]+/g, " ").replace(/\s+/g, " ").trim();
  return cleaned.length > 0 ? `by ${cleaned}` : "via MCP";
}

/**
 * Write `content` to `absPath` atomically (write-to-temp + rename).
 *
 * A plain `fs.writeFile(absPath, ...)` with flag "w" opens the target with
 * O_TRUNC, zeroing the file BEFORE any byte is written. A process kill (OOM,
 * SIGKILL, Claude Desktop force-quit, power loss) in that window leaves a
 * zero-byte note, and any uncommitted content is unrecoverable (#427). We
 * write to a unique temp file on the SAME filesystem (⇒ `fs.rename` is atomic
 * on POSIX) and rename over the target, so a crash sees either the old file
 * intact or the new file complete — never an empty intermediate. The temp name
 * is per-pid + random so a concurrent CLI writer (not covered by this process's
 * writeMutex) can't collide on it. On the happy path it is renamed away before
 * any git staging and is unlinked on a caught error.
 *
 * The temp lives under `<vaultRoot>/.schist/tmp/`, NOT alongside the target.
 * A hard kill (OOM/SIGKILL/force-quit/power-loss) in the write→rename window
 * runs no `catch` cleanup, so the temp is orphaned. In the target's own
 * directory — a synced scope like `notes/` — the next `schist sync push` stages
 * and commits that junk-named orphan (possibly a truncated partial note) to the
 * hub and every spoke (#433). `.schist/` is gitignored and never a sync scope
 * target, so a leaked orphan there is inert; it is inside the vault tree, hence
 * same filesystem as the target, so the rename stays atomic across the two dirs.
 *
 * Fallback: if `.schist/` turns out to be on a DIFFERENT filesystem than the
 * note (fs.rename raises EXDEV — e.g. a vault on NFS with `.schist` symlinked to
 * local disk), retry the write with a temp in the target's OWN directory, which
 * is guaranteed same-fs. That write forgoes the #433 orphan protection, but a
 * rare orphan beats a total write outage.
 * Mirrors the CLI's markdown_io._atomic_write / sync._atomic_write_hook.
 */
async function atomicWriteFile(absPath: string, content: string, vaultRoot: string): Promise<void> {
  const writeVia = async (dir: string): Promise<void> => {
    const tmpPath = path.join(
      dir,
      `.${path.basename(absPath)}.${process.pid}.${randomBytes(6).toString("hex")}.tmp`
    );
    try {
      await fs.writeFile(tmpPath, content, "utf-8");
      // Preserve the target's existing mode across the rename. fs.writeFile created
      // the temp with the default (0666 & ~umask, ~0644), so an existing note with
      // tighter or looser perms would otherwise be silently reset — a change git
      // can't surface (it tracks only the exec bit). Best-effort: a brand-new note
      // (no prior file) keeps the default create mode, matching the old writeFile.
      try {
        const { mode } = await fs.stat(absPath);
        await fs.chmod(tmpPath, mode);
      } catch (e) {
        // ENOENT is the expected "brand-new note, no prior file" case — keep the
        // default create mode. Any OTHER error from this stat-then-chmod pair
        // (stat EACCES/EIO/stale NFS handle; chmod EPERM/EROFS) means the target
        // exists but we couldn't faithfully carry its mode across the rename;
        // swallowing it would silently reset the note's perms on a shared hub —
        // a git-invisible but real change. Re-raise so the write aborts loudly
        // (#443). writeVia's outer catch unlinks the temp.
        if ((e as NodeJS.ErrnoException)?.code !== "ENOENT") throw e;
      }
      await fs.rename(tmpPath, absPath);
    } catch (e) {
      try {
        await fs.unlink(tmpPath);
      } catch {
        /* temp file may not exist if writeFile itself failed — ignore */
      }
      throw e;
    }
  };

  const staging = path.join(vaultRoot, ".schist", "tmp");
  await fs.mkdir(staging, { recursive: true });
  try {
    await writeVia(staging);
  } catch (e) {
    // EXDEV only: .schist is on another filesystem than the note. Any other
    // error (ENOSPC, EACCES, …) is a real failure — writeVia already unlinked
    // the temp, so re-raise. The fallback temp lives in the note's own dir.
    if ((e as NodeJS.ErrnoException)?.code !== "EXDEV") throw e;
    await writeVia(path.dirname(absPath));
  }
}

export async function writeNote(
  vaultRoot: string,
  relPath: string,
  content: string,
  commitTitle?: string,
  owner?: string,
  opts?: { exclusive?: boolean }
): Promise<WriteResult> {
  assertPathSafe(vaultRoot, relPath);
  // Prefer the caller-supplied title — gray-matter folds long or special-char
  // titles to `>-` / `|-`, so regex-parsing the rendered YAML produced commit
  // messages like "write >- — via MCP" (issue #104). Fall back to relPath
  // when no title is provided.
  const rawTitle = commitTitle && commitTitle.trim().length > 0 ? commitTitle : relPath;
  const title = sanitizeCommitTitle(rawTitle);
  // exclusive: write with O_EXCL ("wx") so the create FAILS with EEXIST if the
  // path already exists on the checked-out write branch. This is the ONLY
  // race-safe collision check for create_note (#408): a pre-lock existence
  // probe is a TOCTOU — two concurrent same-title creates both see the path
  // free, then serialize inside the mutex and the second truncates the first.
  // With O_EXCL the loser's write throws EEXIST inside the lock and create_note
  // retries the next candidate. Also correct across branch skew: the check now
  // runs post-checkout, against the write branch the note actually lands on,
  // not whatever branch happened to be checked out when the path was chosen.
  return withWriteLock(
    vaultRoot,
    relPath,
    `feat(schist): write ${title} — ${attribution(owner)}`,
    async (absPath) => {
      if (opts?.exclusive) {
        // O_EXCL create — the race-safe collision check (#408). This MUST stay a
        // direct write: a temp-file + rename would silently clobber an existing
        // note and defeat the EEXIST guard create_note relies on. A fresh create
        // has no prior content to lose to a mid-write kill, so the truncation
        // window that atomicWriteFile closes (#427) does not apply here.
        await fs.writeFile(absPath, content, { encoding: "utf-8", flag: "wx" });
      } else {
        await atomicWriteFile(absPath, content, vaultRoot);
      }
    }
  );
}

export async function appendToNote(
  vaultRoot: string,
  relPath: string,
  addition: string,
  owner?: string
): Promise<WriteResult> {
  assertPathSafe(vaultRoot, relPath);
  return withWriteLock(
    vaultRoot,
    relPath,
    `feat(schist): append to ${sanitizeCommitTitle(relPath)} — ${attribution(owner)}`,
    async (absPath) => {
      let existing = "";
      try {
        existing = await fs.readFile(absPath, "utf-8");
      } catch (e) {
        // ENOENT is the expected "note doesn't exist yet, create it" case. ANY
        // other read error (EACCES, EIO, stale NFS handle) must NOT be swallowed:
        // leaving `existing=""` would make atomicWriteFile overwrite the note
        // with ONLY the addition, erasing all prior content (#449). Re-raise so
        // the append aborts loudly and the existing note is preserved.
        if ((e as NodeJS.ErrnoException)?.code !== "ENOENT") throw e;
      }
      const newContent = existing + (existing.endsWith("\n") ? "" : "\n") + addition;
      await atomicWriteFile(absPath, newContent, vaultRoot);
    }
  );
}

/**
 * Replace an existing note's content. Identical to writeNote except for the
 * commit verb ("update" vs "write") so `git log --oneline` distinguishes a
 * curation edit from an initial create. The dedup path in withWriteLock makes
 * a no-op update (content unchanged) return `committed: false` rather than
 * churning the history. Issue #119.
 *
 * `commitTitle` may be a function of the note's content as read inside the
 * lock, so the subject names the note as committed, not as it was before a
 * concurrent edit (#724).
 */
export async function updateNote(
  vaultRoot: string,
  relPath: string,
  commitTitle: string | undefined | ((current: string) => string | undefined),
  owner: string | undefined,
  transform: (current: string) => string
): Promise<WriteResult> {
  return replaceNote("update", vaultRoot, relPath, commitTitle, owner, transform);
}

/**
 * updateNote with writeNote's `write` verb: a read-modify-write whose commit
 * reads as a write (add_connection). The transform sees the note as read
 * inside the lock (#724).
 */
export async function rewriteNote(
  vaultRoot: string,
  relPath: string,
  commitTitle: string | undefined | ((current: string) => string | undefined),
  owner: string | undefined,
  transform: (current: string) => string
): Promise<WriteResult> {
  return replaceNote("write", vaultRoot, relPath, commitTitle, owner, transform);
}

async function replaceNote(
  verb: "update" | "write",
  vaultRoot: string,
  relPath: string,
  commitTitle: string | undefined | ((current: string) => string | undefined),
  owner: string | undefined,
  transform: (current: string) => string
): Promise<WriteResult> {
  assertPathSafe(vaultRoot, relPath);
  const subject = (raw: string | undefined): string =>
    `feat(schist): ${verb} ${sanitizeCommitTitle(raw && raw.trim().length > 0 ? raw : relPath)} — ${attribution(owner)}`;
  let current: string | undefined;
  const message =
    typeof commitTitle === "function"
      ? () => subject(current === undefined ? undefined : commitTitle(current))
      : subject(commitTitle);
  return withWriteLock(
    vaultRoot,
    relPath,
    message,
    async (absPath) => {
      // Symlink/containment guard runs in withWriteLock, post-checkout,
      // before this callback (#323).
      // Re-read the note INSIDE the write lock (after checkout) and build the
      // new content from the fresh on-disk state. If the note vanished since the
      // handler's pre-lock read — e.g. a concurrent delete_note committed in the
      // window — abort with NOT_FOUND rather than resurrecting it from stale
      // content. #119.
      let bytes: Buffer;
      try {
        bytes = await fs.readFile(absPath);
      } catch {
        throw { error: "NOT_FOUND", message: `Note not found: ${relPath}` };
      }
      // Strict UTF-8, as ingest reads the note: an undecodable note is
      // refused (NoteDecodeError) rather than rewritten with U+FFFD.
      const read = decodeNoteBytes(bytes, relPath);
      current = read;
      await atomicWriteFile(absPath, transform(read), vaultRoot);
    }
  );
}

/**
 * Delete a note via `git rm`, optionally repairing notes that linked to it in
 * the SAME commit (the cascade path — see delete_note in tools.ts). Issue #119.
 *
 * `repairs` are transforms applied to each linker as read INSIDE the lock, so
 * an edit that lands between the caller's scan and the lock is kept rather
 * than overwritten with a stale repaired copy (#724). A repair whose file
 * vanished, or whose transform returns its input unchanged, is skipped.
 * Order matters: `git rm` runs FIRST (it's the operation most likely
 * to fail — e.g. target untracked on the write branch), then the repairs are
 * written + staged, then a single commit lands the deletion and edge cleanup
 * atomically. On ANY failure we roll back ONLY the paths this call touched
 * (via `git restore`) before rethrowing,
 * because a later unrelated write commits ALL staged paths (withWriteLock's
 * `git commit` has no pathspec) — leftover staged repairs would otherwise leak
 * into the next commit. We do NOT reuse withWriteLock: it stages exactly one
 * path and short-circuits on an empty diff, neither of which fits a multi-file
 * delete. `git rm` of a tracked file always produces a staged change.
 */
export async function deleteNote(
  vaultRoot: string,
  relPath: string,
  noteTitle: string,
  owner?: string,
  repairs: Array<{ relPath: string; transform: (current: string) => string }> = [],
  prepareRepairs?: () => Promise<void>,
): Promise<WriteResult & { repaired: string[] }> {
  assertPathSafe(vaultRoot, relPath);
  for (const r of repairs) assertPathSafe(vaultRoot, r.relPath);
  const title = sanitizeCommitTitle(noteTitle && noteTitle.trim().length > 0 ? noteTitle : relPath);
  const release = await writeMutex.acquire();
  try {
    return await underVaultLock(vaultRoot, async (vlock) => {
      const lockWait = new IndexLockWait();
      const branch = await getWriteBranch(vaultRoot);
      await ensureBranch(vaultRoot, branch);
      // Same option-injection hardening as withWriteLock: trailing "--" is
      // universal, and NO --end-of-options — `git checkout` only honors that flag
      // after 2.43 (fails on ≤2.43), so with endOfOptionsArgs()'s ≥2.24 gate it
      // broke every delete on the common HPC git 2.43.x (#444).
      // assertValidWriteBranch is the real, version-independent defense.
      await gitWaitingForIndexLock(vaultRoot, ["checkout", branch, "--"], lockWait);
      await assertAttachedToWriteBranch(vaultRoot, branch);

      // Nothing is staged yet, so a lost lock propagates without a rollback.
      vlock.assertStillHeld();
      // `git rm` does not pass through assertResolvesInside, so refuse here,
      // before anything is removed or repaired. A missing path is left to the
      // steps below.
      const realRoot = await fs.realpath(vaultRoot);
      for (const p of [relPath, ...repairs.map(r => r.relPath)]) {
        const real = await fs.realpath(path.resolve(vaultRoot, p)).catch(() => null);
        if (real !== null) refuseReservedDir(realRoot, real);
      }
      // Only the paths this call staged or wrote: rolling back a skipped repair
      // would restore a linker someone deleted, or fail on one HEAD never had.
      await assertCleanWritePaths(vaultRoot, [relPath, ...repairs.map(r => r.relPath)]);
      if (prepareRepairs) await prepareRepairs();
      vlock.assertStillHeld();
      const touched = [relPath];
      try {
        // Before staging, for landedViaConcurrentCommit below.
        const headBeforeStage = await headOrNull(vaultRoot);
        await gitWaitingForIndexLock(vaultRoot, ["--literal-pathspecs", "rm", "--quiet", "--", relPath], lockWait);

        for (const r of repairs) {
          // Post-checkout symlink/containment guard before writing through the
          // repair path (a write-branch symlink could redirect outside the vault;
          // the `git rm` of the delete target above is safe — it removes the link
          // rather than writing through it). #119.
          const absPath = path.resolve(vaultRoot, r.relPath);
          let current: string;
          try {
            await assertResolvesInside(vaultRoot, r.relPath);
            current = decodeNoteBytes(await fs.readFile(absPath), r.relPath);
          } catch (e) {
            if ((e as NodeJS.ErrnoException).code === "ENOENT") continue;
            if (e && typeof e === "object" && "error" in e) throw e;
            throw { error: "VALIDATION_ERROR", message: `Cascade cannot read ${r.relPath}: ${(e as NodeJS.ErrnoException).code ?? "read failed"}` };
          }
          const next = r.transform(current);
          if (next === current) continue;
          touched.push(r.relPath);
          await atomicWriteFile(absPath, next, vaultRoot);
          await gitWaitingForIndexLock(vaultRoot, ["--literal-pathspecs", "add", "--", r.relPath], lockWait);
        }

        // NEVER --no-verify — hard coded out (mirrors withWriteLock). Commit
        // runs the synchronous post-commit ingest hook, so it needs the larger
        // ceiling — the 30s default killed deletes on large vaults (#324).
        //
        // As in withWriteLock: the ref moves BEFORE post-commit runs, so a
        // timeout during a slow hook can kill a commit that already landed.
        // Without the HEAD re-check, that case fell through to the rollback
        // below, whose `git restore --source=HEAD -- <path>` referenced the NEW
        // HEAD (which no longer has the path), failed, and was swallowed —
        // while the caller was told the delete failed (#336). Now the rollback
        // only runs when the commit genuinely did not land, which is exactly
        // when `--source=HEAD` is correct.
        const staged = await stagedEntries(vaultRoot, touched);
        // A lost lock here takes the rollback below: the deletion is staged.
        vlock.assertStillHeld();
        let commitWarning: string | undefined;
        try {
          const outcome = await commitWaitingForIndexLock(
            vaultRoot,
            `feat(schist): delete ${title} — ${attribution(owner)}`,
            touched,
            headBeforeStage,
            staged,
            lockWait,
          );
          // Already on the branch via a concurrent commit: no rollback.
          if (outcome === "landed") {
            const sha = await git(vaultRoot, ["rev-parse", "HEAD"]);
            return { path: relPath, commitSha: sha, committed: true, commitWarning: CONCURRENT_COMMIT_WARNING, repaired: touched.slice(1) };
          }
        } catch (e) {
          if (!isGitTimeout(e)) throw e;
          let headNow: string | null = null;
          try {
            headNow = await git(vaultRoot, ["rev-parse", "HEAD"]);
          } catch {
            // Unreadable HEAD — treat as "commit did not land"; outer rollback runs.
          }
          // A rev-parse FAILURE here (headNow === null) is deliberately treated
          // as "did not land" — the conservative direction: rethrow GIT_TIMEOUT
          // and run the rollback rather than claim a success we can't confirm.
          // The false-negative (delete actually committed but HEAD was
          // momentarily unreadable) self-corrects: a retried deleteNote hits
          // `git rm` on a now-untracked path and fails fast rather than
          // double-deleting.
          if (headNow === null || headNow === headBeforeTimedOutAttempt(e)) throw e;
          commitWarning =
            "committed; post-commit ingest still running or timed out — the index may lag this delete until the next ingest";
        }
        const sha = await git(vaultRoot, ["rev-parse", "HEAD"]);
        return {
          path: relPath,
          commitSha: sha,
          committed: true,
          // Linkers whose repair was actually written (touched[0] is the note).
          repaired: touched.slice(1),
          ...(commitWarning !== undefined ? { commitWarning } : {}),
        };
      } catch (e) {
        // Roll back ONLY the paths this delete touched (the removed note + any
        // repaired linkers), NOT the whole tree. A `git reset --hard HEAD` here
        // would also discard unrelated uncommitted edits elsewhere in the vault
        // (human edits, pre-existing staged work) on any delete failure. `git
        // restore --source=HEAD --staged --worktree` un-deletes / un-modifies
        // exactly these paths. The restore gets its own index-lock allowance:
        // a commit that ran out of waiting usually failed on a lock that is
        // still held, and a swallowed restore failure left the deletion staged
        // for the next commit or sync to land under its own message, while the
        // caller was told the delete failed (#719).
        try {
          await gitWaitingForIndexLock(
            vaultRoot,
            ["--literal-pathspecs", "restore", "--staged", "--worktree", "--source=HEAD", "--", ...touched],
            new IndexLockWait(),
          );
        } catch (restoreErr) {
          throw deleteLeftStaged(touched, e, restoreErr);
        }
        throw e;
      }
    });
  } finally {
    release();
  }
}
