// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { writeNote, appendToNote, updateNote, deleteNote, writeMutex, vaultLockWaitMs } from "../src/git-writer.js";
import * as fs from "fs/promises";
import * as path from "path";
import * as os from "os";
import { execFile as execFileCb, execFileSync } from "child_process";
import { promisify } from "util";
import { fileURLToPath } from "url";
import { localSchistWrapperScript, spawnHolder } from "./local-schist-bin.js";
import { _resetVaultLockWarningForTests } from "../src/vault-lock.js";
import { jest } from "@jest/globals";

const execFile = promisify(execFileCb);

const createdDirs = new Set<string>();

async function makeTempVault(): Promise<string> {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), "schist-test-"));
  createdDirs.add(dir);
  await execFile("git", ["init"], { cwd: dir });
  await execFile("git", ["config", "user.email", "test@test.com"], { cwd: dir });
  await execFile("git", ["config", "user.name", "Test"], { cwd: dir });
  await fs.writeFile(path.join(dir, "schist.yaml"), "name: test\nwrite_branch: drafts\n");
  await execFile("git", ["add", "."], { cwd: dir });
  await execFile("git", ["commit", "-m", "init"], { cwd: dir });
  return dir;
}

describe("git-writer", () => {
  afterAll(async () => {
    for (const dir of createdDirs) {
      await fs.rm(dir, { recursive: true, force: true });
    }
  });
  test("SYNC_DIRTY: refuses to write over an unfinished rebase, leaving the tree untouched (#724)", async () => {
    // A killed `sync pull` leaves rebase-merge/ behind. Writing on top of it
    // would commit to the branch, and the next sync's `rebase --abort` would
    // reset the branch and drop that commit after the tool reported success.
    const vault = await makeTempVault();
    const { stdout } = await execFile("git", ["rev-parse", "--git-path", "rebase-merge"], { cwd: vault });
    await fs.mkdir(path.resolve(vault, stdout.trim()));
    const head = (await execFile("git", ["rev-parse", "HEAD"], { cwd: vault })).stdout;
    await expect(writeNote(vault, "notes/n.md", "---\ntitle: N\n---\nbody")).rejects.toMatchObject({
      error: "SYNC_DIRTY",
      message: expect.stringContaining("unfinished rebase"),
    });
    await expect(deleteNote(vault, "schist.yaml", "schist")).rejects.toMatchObject({ error: "SYNC_DIRTY" });
    await expect(fs.access(path.join(vault, "notes", "n.md"))).rejects.toThrow();
    expect((await execFile("git", ["rev-parse", "HEAD"], { cwd: vault })).stdout).toBe(head);
  });

  test("vaultLockWaitMs keeps the wait finite and below Node's timer limit", () => {
    const prev = process.env.SCHIST_VAULT_LOCK_WAIT_MS;
    try {
      for (const [raw, want] of [["Infinity", 10000], ["NaN", 10000], ["-5", 10000], ["1e12", 600000], ["2500", 2500]] as const) {
        process.env.SCHIST_VAULT_LOCK_WAIT_MS = raw;
        expect(vaultLockWaitMs()).toBe(want);
      }
    } finally {
      if (prev === undefined) delete process.env.SCHIST_VAULT_LOCK_WAIT_MS;
      else process.env.SCHIST_VAULT_LOCK_WAIT_MS = prev;
    }
  });

  test("PATH_TRAVERSAL: rejects writes outside vault root", async () => {
    const vault = await makeTempVault();
    await expect(writeNote(vault, "../../etc/passwd", "evil")).rejects.toMatchObject({
      error: "PATH_TRAVERSAL",
    });
  });

  test("Mutex: two concurrent writes serialize without corruption", async () => {
    const vault = await makeTempVault();

    const [r1, r2] = await Promise.all([
      writeNote(vault, "notes/note1.md", "---\ntitle: Note 1\n---\nBody 1"),
      writeNote(vault, "notes/note2.md", "---\ntitle: Note 2\n---\nBody 2"),
    ]);

    expect(r1.commitSha).toBeDefined();
    expect(r2.commitSha).toBeDefined();
    expect(r1.commitSha).not.toBe(r2.commitSha);

    const content1 = await fs.readFile(path.join(vault, "notes", "note1.md"), "utf-8");
    const content2 = await fs.readFile(path.join(vault, "notes", "note2.md"), "utf-8");
    expect(content1).toContain("Note 1");
    expect(content2).toContain("Note 2");
  }, 30000);

  test("WRITE_TIMEOUT: second call rejects when mutex held past timeout", async () => {
    const { Mutex } = await import("async-mutex");
    const mutex = new Mutex();

    const release = await mutex.acquire();

    const raceResult = await Promise.race([
      mutex.acquire().then(() => "acquired"),
      new Promise<string>((resolve) => setTimeout(() => resolve("timeout"), 200)),
    ]);

    expect(raceResult).toBe("timeout");
    release();
  });

  test("writeNote: rejects with WRITE_TIMEOUT when mutex is held and subsequent write succeeds after release", async () => {
    const vault = await makeTempVault();

    // Hold the shared write mutex for 12 s — longer than the 10 s withTimeout threshold
    const release = await writeMutex.acquire();
    const holdTimer = setTimeout(release, 12000);

    // writeNote should time out because the mutex is held
    await expect(
      writeNote(vault, "notes/blocked.md", "---\ntitle: Blocked\n---\nBody")
    ).rejects.toMatchObject({ error: "WRITE_TIMEOUT" });

    // Release early so the test doesn't take 12 s
    clearTimeout(holdTimer);
    release();

    // After release the mutex must be acquirable — a subsequent write must succeed
    const result = await writeNote(
      vault,
      "notes/after-timeout.md",
      "---\ntitle: After Timeout\n---\nBody"
    );
    expect(result.commitSha).toBeDefined();
    expect(result.path).toBe("notes/after-timeout.md");
  }, 30000);

  test("dedup: re-writing identical content does not create a second commit (#104)", async () => {
    const vault = await makeTempVault();
    const content = "---\ntitle: Dedup\n---\nBody";

    const first = await writeNote(vault, "notes/dup.md", content, "Dedup");
    expect(first.committed).toBe(true);

    const second = await writeNote(vault, "notes/dup.md", content, "Dedup");
    expect(second.committed).toBe(false);
    expect(second.commitSha).toBe(first.commitSha);

    // A real follow-up edit must still commit
    const third = await writeNote(vault, "notes/dup.md", content + "\nmore", "Dedup");
    expect(third.committed).toBe(true);
    expect(third.commitSha).not.toBe(first.commitSha);
  }, 30000);

  // Plant a symlink at notes/x.md on the write branch (drafts) pointing at a
  // file outside the vault, while the base branch has no such path. A lexical
  // pre-checkout check cannot see the symlink; only the in-lock post-checkout
  // guard can. Shared by the two branch-skew tests below (#323).
  async function plantWriteBranchSymlink(vault: string): Promise<string> {
    const { stdout } = await execFile("git", ["rev-parse", "--abbrev-ref", "HEAD"], { cwd: vault });
    const baseBranch = stdout.trim();
    const outside = path.join(path.dirname(vault), `outside-${path.basename(vault)}.txt`);
    await fs.writeFile(outside, "SECRET", "utf-8");
    await execFile("git", ["checkout", "-b", "drafts"], { cwd: vault });
    await fs.mkdir(path.join(vault, "notes"), { recursive: true });
    await fs.symlink(outside, path.join(vault, "notes", "x.md"));
    await execFile("git", ["add", "-A"], { cwd: vault });
    await execFile("git", ["commit", "-m", "symlink on write branch"], { cwd: vault });
    await execFile("git", ["checkout", baseBranch], { cwd: vault });
    return outside;
  }

  test("writeNote refuses to write through a symlink that exists only on the write branch (#323)", async () => {
    const vault = await makeTempVault();
    const outside = await plantWriteBranchSymlink(vault);

    await expect(writeNote(vault, "notes/x.md", "pwned")).rejects.toMatchObject({
      error: "PATH_TRAVERSAL",
    });
    expect(await fs.readFile(outside, "utf-8")).toBe("SECRET"); // never written through
    await fs.rm(outside, { force: true });
  }, 30000);

  test("appendToNote refuses to append through a symlink that exists only on the write branch (#323)", async () => {
    const vault = await makeTempVault();
    const outside = await plantWriteBranchSymlink(vault);

    await expect(appendToNote(vault, "notes/x.md", "pwned")).rejects.toMatchObject({
      error: "PATH_TRAVERSAL",
    });
    expect(await fs.readFile(outside, "utf-8")).toBe("SECRET"); // never read or written through
    await fs.rm(outside, { force: true });
  }, 30000);

  test("writeNote to a brand-new subdirectory still succeeds (guard runs after mkdir, #323)", async () => {
    const vault = await makeTempVault();
    const result = await writeNote(vault, "notes/newdir/fresh.md", "---\ntitle: Fresh\n---\nBody");
    expect(result.committed).toBe(true);
    const { stdout } = await execFile("git", ["show", "drafts:notes/newdir/fresh.md"], { cwd: vault });
    expect(stdout).toContain("Fresh");
  }, 30000);

  test("commit title is sanitized: newlines collapsed, length capped", async () => {
    const vault = await makeTempVault();
    const evilTitle = "first line\nsecond line\r\n# would-be-comment\n\n\ntrailing";
    await writeNote(vault, "notes/evil.md", "---\ntitle: x\n---\nBody", evilTitle);
    const { stdout: oneLine } = await execFile("git", ["log", "-1", "--pretty=%s"], { cwd: vault });
    expect(oneLine.trim()).toBe(
      "feat(schist): write first line second line # would-be-comment trailing — via MCP"
    );
    // %B (full message) must also be a single subject line — no body paragraphs.
    const { stdout: fullMsg } = await execFile("git", ["log", "-1", "--pretty=%B"], { cwd: vault });
    expect(fullMsg.trim().split("\n").length).toBe(1);

    // Length cap (197 chars + "...")
    const longTitle = "x".repeat(500);
    await writeNote(vault, "notes/long.md", "---\ntitle: y\n---\nBody", longTitle);
    const { stdout: longLine } = await execFile("git", ["log", "-1", "--pretty=%s"], { cwd: vault });
    const subj = longLine.trim();
    expect(subj).toMatch(/^feat\(schist\): write x{197}\.\.\. — via MCP$/);
  }, 30000);

  test("commit message uses caller-supplied title, not folded YAML ('>-') (#104)", async () => {
    const vault = await makeTempVault();
    const longTitle =
      "Very long title that goes on for many words and might trigger line folding behavior";
    // gray-matter folds this title to `title: >-\n  <body>` — the old regex
    // captured `>-` as the title. The fix is the explicit commitTitle arg.
    const body = `---\ntitle: >-\n  ${longTitle}\n---\nBody`;

    await writeNote(vault, "notes/folded.md", body, longTitle);

    const { stdout } = await execFile("git", ["log", "-1", "--pretty=%s"], { cwd: vault });
    expect(stdout.trim()).toBe(`feat(schist): write ${longTitle} — via MCP`);
    expect(stdout).not.toContain(">-");
  }, 30000);

  test("write_branch with trailing inline comment is honored, not silently 'drafts' (#277)", async () => {
    const vault = await makeTempVault();
    await fs.writeFile(
      path.join(vault, "schist.yaml"),
      "name: test\nwrite_branch: custom-notes  # inline comment is valid YAML\n"
    );
    await execFile("git", ["add", "schist.yaml"], { cwd: vault });
    await execFile("git", ["commit", "-m", "set write_branch with comment"], { cwd: vault });

    await writeNote(vault, "notes/branch-check.md", "---\ntitle: Branch Check\n---\nBody");

    const { stdout } = await execFile("git", ["branch", "--show-current"], { cwd: vault });
    expect(stdout.trim()).toBe("custom-notes");
    const { stdout: branches } = await execFile("git", ["branch", "--list", "drafts"], { cwd: vault });
    expect(branches.trim()).toBe("");
  }, 30000);

  test("quoted write_branch value still parses (#277 regression guard)", async () => {
    const vault = await makeTempVault();
    await fs.writeFile(
      path.join(vault, "schist.yaml"),
      'name: test\nwrite_branch: "quoted-branch"\n'
    );
    await execFile("git", ["add", "schist.yaml"], { cwd: vault });
    await execFile("git", ["commit", "-m", "quoted write_branch"], { cwd: vault });

    await writeNote(vault, "notes/quoted-check.md", "---\ntitle: Quoted\n---\nBody");

    const { stdout } = await execFile("git", ["branch", "--show-current"], { cwd: vault });
    expect(stdout.trim()).toBe("quoted-branch");
  }, 30000);

  test("Mutex: lock is NOT left held after withTimeout fires", async () => {
    const { Mutex, withTimeout } = await import("async-mutex");

    // 50 ms timeout — short enough to fire in the test
    const timedMutex = withTimeout(new Mutex(), 50, new Error("timed out"));

    // Hold the lock indefinitely
    const release = await timedMutex.acquire();

    // A second acquire attempt should reject with our timeout error
    await expect(timedMutex.acquire()).rejects.toThrow("timed out");

    // Release the original holder — the mutex must become available again
    release();

    // If the mutex were permanently locked, this would hang; wrap with a 500 ms wall clock guard
    const acquireAfterRelease = await Promise.race([
      timedMutex.acquire().then((rel) => { rel(); return "ok"; }),
      new Promise<string>((_, rej) => setTimeout(() => rej(new Error("mutex still locked after timeout")), 500)),
    ]);

    expect(acquireAfterRelease).toBe("ok");
  });

  // #427: writes go through a temp file + atomic rename so a mid-write kill
  // can never leave a zero-byte note. #447 moved the temp OUT of the note dir
  // into <vault>/.schist/tmp/ (gitignored, non-scope) so a crash-orphaned temp
  // can't be committed to the hub. Observable guarantee: the final content is
  // correct, the temp is staged under .schist/tmp/, and no `.tmp` scratch file
  // is left in the note dir. (Per-function routing is asserted in
  // git-writer-hardening.test.ts "#433"; this keeps the end-to-end triple.)
  test("ATOMIC: writeNote/updateNote/appendToNote route temps through .schist/tmp", async () => {
    const vault = await makeTempVault();
    const rel = "notes/atomic.md";

    await writeNote(vault, rel, "---\ntitle: Atomic\n---\nv1");
    await updateNote(vault, rel, "Atomic", undefined, () => "---\ntitle: Atomic\n---\nv2");
    await appendToNote(vault, rel, "appended line");

    const content = await fs.readFile(path.join(vault, rel), "utf-8");
    expect(content).toContain("v2");
    expect(content).toContain("appended line");

    // Temp staging happened under the gitignored .schist/ runtime dir…
    await expect(fs.stat(path.join(vault, ".schist", "tmp"))).resolves.toBeTruthy();
    // …and NOT in the synced note directory (#447): no `.tmp` orphan there.
    const entries = await fs.readdir(path.join(vault, "notes"));
    expect(entries.filter((e) => e.endsWith(".tmp"))).toEqual([]);
    expect(entries).toContain("atomic.md");
  }, 30000);

  // #427 regression guard: the exclusive-create path must NOT be routed through
  // temp+rename — that would silently clobber an existing note and defeat the
  // O_EXCL collision check (#408). A second exclusive create must still fail.
  test("ATOMIC: exclusive create still rejects on an existing path (O_EXCL preserved)", async () => {
    const vault = await makeTempVault();
    const rel = "notes/excl.md";

    await writeNote(vault, rel, "---\ntitle: Excl\n---\nfirst", undefined, undefined, {
      exclusive: true,
    });
    await expect(
      writeNote(vault, rel, "---\ntitle: Excl\n---\nSECOND", undefined, undefined, {
        exclusive: true,
      })
    ).rejects.toMatchObject({ code: "EEXIST" });

    // The original content survives — the failed exclusive create did not clobber it.
    const content = await fs.readFile(path.join(vault, rel), "utf-8");
    expect(content).toContain("first");
    expect(content).not.toContain("SECOND");
  }, 30000);

  // #427 follow-up: the atomic rename swaps the note's inode, so the write must
  // carry the target's prior mode forward — otherwise a note with custom perms
  // is silently reset (a change git can't show, since it tracks only the exec
  // bit). Skipped on Windows, where POSIX mode bits don't apply.
  (process.platform === "win32" ? test.skip : test)(
    "ATOMIC: update preserves the note's existing file mode",
    async () => {
      const vault = await makeTempVault();
      const rel = "notes/perm.md";

      await writeNote(vault, rel, "---\ntitle: Perm\n---\nv1");
      const abs = path.join(vault, rel);
      await fs.chmod(abs, 0o640);

      await updateNote(vault, rel, "Perm", undefined, () => "---\ntitle: Perm\n---\nv2");

      const mode = (await fs.stat(abs)).mode & 0o777;
      expect(mode).toBe(0o640);
    },
    30000
  );
});

// #724: every index write holds the CLI's cross-process vault write lock
// (<vault>/.schist/write.lock) through a `schist lock hold` helper.
describe("git-writer under the vault write lock (#724)", () => {
  const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
  const prevBin = process.env.SCHIST_LOCK_BIN;
  const prevWait = process.env.SCHIST_VAULT_LOCK_WAIT_MS;
  let binDir: string;
  let wrapper: string;

  beforeAll(async () => {
    binDir = await fs.mkdtemp(path.join(os.tmpdir(), "schist-lockbin-"));
    createdDirs.add(binDir);
    wrapper = path.join(binDir, "schist");
    await fs.writeFile(wrapper, localSchistWrapperScript(repoRoot), { mode: 0o755 });
    process.env.SCHIST_LOCK_BIN = wrapper;
  });

  afterAll(async () => {
    if (prevBin === undefined) delete process.env.SCHIST_LOCK_BIN;
    else process.env.SCHIST_LOCK_BIN = prevBin;
    if (prevWait === undefined) delete process.env.SCHIST_VAULT_LOCK_WAIT_MS;
    else process.env.SCHIST_VAULT_LOCK_WAIT_MS = prevWait;
    for (const dir of createdDirs) await fs.rm(dir, { recursive: true, force: true });
  });

  // These tests rely on the real helper. The fallback logs once per module,
  // so reset that flag and fail any test that took the fallback.
  let errSpy: ReturnType<typeof jest.spyOn>;
  beforeEach(() => {
    _resetVaultLockWarningForTests();
    errSpy = jest.spyOn(console, "error");
  });
  afterEach(() => {
    const fallbacks = errSpy.mock.calls.filter((c: unknown[]) => String(c[0]).includes("cross-process vault lock unavailable"));
    errSpy.mockRestore();
    expect(fallbacks).toEqual([]);
  });

  /** A pre-commit hook that tries the lock and records the helper's exit code (75 = busy). */
  async function installLockProbeHook(vault: string): Promise<string> {
    const probe = path.join(vault, ".schist", "probe");
    await fs.mkdir(path.dirname(probe), { recursive: true });
    await fs.writeFile(
      path.join(vault, ".git", "hooks", "pre-commit"),
      `#!/bin/sh\n"${wrapper}" --vault "${vault}" lock hold --timeout 0.2 </dev/null >/dev/null 2>&1\necho $? > "${probe}"\n`,
      { mode: 0o755 },
    );
    return probe;
  }

  const headSubject = async (vault: string) =>
    (await execFile("git", ["log", "-1", "--format=%s"], { cwd: vault })).stdout.trim();

  test("writeNote holds the vault flock while it writes and commits", async () => {
    const vault = await makeTempVault();
    const probe = await installLockProbeHook(vault);
    await writeNote(vault, "notes/a.md", "---\ntitle: a\n---\nx\n", "a", "tester");
    expect((await fs.readFile(probe, "utf-8")).trim()).toBe("75");
  }, 60000);

  test("deleteNote holds the vault flock while it removes and commits", async () => {
    const vault = await makeTempVault();
    await writeNote(vault, "notes/d.md", "---\ntitle: d\n---\nx\n", "d", "tester");
    const probe = await installLockProbeHook(vault);
    await deleteNote(vault, "notes/d.md", "d", "tester");
    expect((await fs.readFile(probe, "utf-8")).trim()).toBe("75");
  }, 60000);

  test("lock lost after the write: written-but-uncommitted, nothing committed", async () => {
    const vault = await makeTempVault();
    const rel = "notes/lost.md";
    await writeNote(vault, rel, "---\ntitle: lost\n---\nv1\n", "lost", "tester");
    const before = await headSubject(vault);
    // The transform runs inside the lock, after the pre-write check: SIGKILL
    // the helper holding this vault's lock there, and wait until it is gone,
    // so the pre-commit check is the one that sees the lock lost.
    const pattern = `--vault ${vault} lock hold`;
    const killHelper = () => {
      execFileSync("pkill", ["-KILL", "-f", "--", pattern]);
      for (let i = 0; i < 200; i++) {
        try { execFileSync("pgrep", ["-f", "--", pattern]); } catch { return; }
        execFileSync("sleep", ["0.05"]);
      }
      throw new Error("lock helper did not die");
    };
    const err = await updateNote(vault, rel, "lost", "tester", () => {
      killHelper();
      return "---\ntitle: lost\n---\nv2\n";
    }).catch((e) => e);
    expect(err).toMatchObject({ error: "GIT_COMMIT_FAILED_FILE_WRITTEN" });
    expect(err.message).toMatch(/written to disk, but committing it failed/);
    expect(err.message).toMatch(/vault write lock lost/);
    expect(await headSubject(vault)).toBe(before);
    expect(await fs.readFile(path.join(vault, rel), "utf-8")).toContain("v2");
  }, 60000);

  test("a silent lock helper is a WRITE_TIMEOUT that names no holder", async () => {
    const vault = await makeTempVault();
    const silent = path.join(binDir, "silent");
    await fs.writeFile(silent, "#!/bin/sh\nexec sleep 60\n", { mode: 0o755 });
    process.env.SCHIST_VAULT_LOCK_WAIT_MS = "300";
    process.env.SCHIST_LOCK_BIN = silent;
    try {
      const err = await writeNote(vault, "notes/s.md", "---\ntitle: s\n---\n", "s", "t").catch((e) => e);
      expect(err).toMatchObject({ error: "WRITE_TIMEOUT" });
      expect(err.message).toContain("did not report in time");
      expect(err.message).not.toMatch(/held by/);
      await expect(fs.access(path.join(vault, "notes", "s.md"))).rejects.toThrow();
    } finally {
      delete process.env.SCHIST_VAULT_LOCK_WAIT_MS;
      process.env.SCHIST_LOCK_BIN = wrapper;
    }
  }, 60000);

  test("lock wait timeout surfaces as WRITE_TIMEOUT naming the holder", async () => {
    const vault = await makeTempVault();
    process.env.SCHIST_VAULT_LOCK_WAIT_MS = "500";
    const holder = await spawnHolder(wrapper, vault);
    try {
      await expect(writeNote(vault, "notes/b.md", "---\ntitle: b\n---\n", "b", "t")).rejects.toMatchObject({
        error: "WRITE_TIMEOUT",
        message: expect.stringMatching(/held by \S+:\d+/),
      });
      // The message reports the wait actually configured, in flat wording.
      const err = await writeNote(vault, "notes/b.md", "---\ntitle: b\n---\n", "b", "t").catch((e) => e);
      expect(err.message).toContain("0.5s");
      expect(err.message).not.toContain("10s");
      expect(err.message).not.toMatch(/\([^)]*\(/);
      await expect(fs.access(path.join(vault, "notes", "b.md"))).rejects.toThrow();
    } finally {
      delete process.env.SCHIST_VAULT_LOCK_WAIT_MS;
      const closed = new Promise((r) => holder.once("close", r));
      holder.stdin.end();
      await closed;
    }
  }, 60000);

  test.each(["staged", "unstaged", "partial", "assume-unchanged", "skip-worktree"])("delete refuses a %s repair before touching any file", async state => {
    const vault = await makeTempVault();
    const git = async (...args: string[]) => (await execFile("git", args, { cwd: vault })).stdout;
    const target = "notes/target.md";
    const linker = "notes/linker.md";
    await writeNote(vault, target, "target");
    await writeNote(vault, linker, "link");
    const head = await git("rev-parse", "HEAD");
    if (["assume-unchanged", "skip-worktree"].includes(state)) await git("update-index", "--" + state, linker);
    await fs.writeFile(path.join(vault, linker), "hand edit");
    if (["staged", "partial"].includes(state)) await git("add", "--", linker);
    if (state === "partial") await fs.appendFile(path.join(vault, linker), " later");
    const staged = await git("show", ":" + linker);
    const disk = await fs.readFile(path.join(vault, linker));
    await expect(deleteNote(vault, target, "target", "t", [
      { relPath: linker, transform: () => "repaired" },
    ])).rejects.toMatchObject({ error: "DIRTY_WRITE_PATH" });
    expect(await git("rev-parse", "HEAD")).toBe(head);
    expect(await git("show", ":" + target)).toBe("target");
    expect(await fs.readFile(path.join(vault, target), "utf8")).toBe("target");
    expect(await git("show", ":" + linker)).toBe(staged);
    expect(await fs.readFile(path.join(vault, linker))).toEqual(disk);
  });

  test("an unreadable repair under the lock rolls back the deletion", async () => {
    const vault = await makeTempVault();
    const target = "notes/delete.md", linker = "notes/linker.md";
    await writeNote(vault, target, "target");
    await writeNote(vault, linker, "original");
    const head = (await execFile("git", ["rev-parse", "HEAD"], { cwd: vault })).stdout;
    const invalid = Buffer.from([0xff]);
    await expect(deleteNote(vault, target, "target", "t", [
      { relPath: linker, transform: () => "repaired" },
    ], async () => { await fs.writeFile(path.join(vault, linker), invalid); }))
      .rejects.toMatchObject({ error: "VALIDATION_ERROR" });
    expect((await execFile("git", ["rev-parse", "HEAD"], { cwd: vault })).stdout).toBe(head);
    expect(await fs.readFile(path.join(vault, target), "utf8")).toBe("target");
    expect(await fs.readFile(path.join(vault, linker))).toEqual(invalid);
  });

  test("deleteNote skips a repair whose file vanished or whose transform changes nothing", async () => {
    const vault = await makeTempVault();
    await writeNote(vault, "notes/d.md", "---\ntitle: d\n---\nx\n", "d", "t");
    await writeNote(vault, "notes/same.md", "---\ntitle: same\n---\nbody\n", "same", "t");
    const res = await deleteNote(vault, "notes/d.md", "d", "t", [
      { relPath: "notes/gone.md", transform: () => "resurrected\n" },
      { relPath: "notes/same.md", transform: (c) => c },
    ]);
    expect(res.committed).toBe(true);
    // Only repairs actually written are reported (#724).
    expect(res.repaired).toEqual([]);
    await expect(fs.access(path.join(vault, "notes", "gone.md"))).rejects.toThrow();
    const files = (await execFile("git", ["show", "--name-only", "--format=", "HEAD"], { cwd: vault })).stdout.trim();
    expect(files).toBe("notes/d.md");
  }, 60000);

  test("deleteNote reports the repairs it applied, and only those", async () => {
    const vault = await makeTempVault();
    await writeNote(vault, "notes/d2.md", "---\ntitle: d2\n---\nx\n", "d2", "t");
    await writeNote(vault, "notes/hit.md", "---\ntitle: hit\n---\nlink\n", "hit", "t");
    await writeNote(vault, "notes/miss.md", "---\ntitle: miss\n---\nbody\n", "miss", "t");
    const second = "notes/hit[2].md";
    const hand = "notes/hit2.md";
    const git = async (...args: string[]) => (await execFile("git", args, { cwd: vault })).stdout.trim();
    await writeNote(vault, second, "link");
    await fs.writeFile(path.join(vault, hand), "staged");
    await git("add", "--", hand);
    await fs.writeFile(path.join(vault, hand), "working");
    const before = await git("rev-parse", "HEAD");
    const res = await deleteNote(vault, "notes/d2.md", "d2", "t", [
      { relPath: "notes/miss.md", transform: (c) => c },
      { relPath: "notes/gone.md", transform: () => "x\n" },
      { relPath: "notes/hit.md", transform: (c) => c.replace("link", "unlinked") },
      { relPath: second, transform: () => "fixed" },
    ]);
    expect(res.repaired).toEqual(["notes/hit.md", second]);
    expect(await git("rev-parse", "HEAD^")).toBe(before);
    expect((await git("diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD")).split("\n")).toEqual([
      "notes/d2.md", "notes/hit.md", second,
    ]);
    expect(await git("show", ":" + hand)).toBe("staged");
    expect(await fs.readFile(path.join(vault, hand), "utf8")).toBe("working");
  }, 60000);
});
