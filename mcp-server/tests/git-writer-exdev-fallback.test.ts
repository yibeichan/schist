// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { afterAll, afterEach, beforeEach, describe, expect, jest, test } from "@jest/globals";
import { execFile as execFileCb } from "child_process";
import * as realFs from "fs/promises";
import * as os from "os";
import * as path from "path";
import { promisify } from "util";

// atomicWriteFile stages its temp under .schist/tmp/ and renames it onto the
// note. When .schist is on another filesystem the rename raises EXDEV and the
// write retries with a temp in the note's own directory. A mocked rename raises
// the error code a cross-device rename would, so the fallback runs on one
// filesystem. Mirrors cli/tests/test_markdown_io.py
// (test_atomic_write_falls_back_to_target_dir_on_cross_fs_exdev and
// test_atomic_write_non_exdev_oserror_still_propagates).

const execFile = promisify(execFileCb);
const createdDirs = new Set<string>();
const STAGING_MARK = path.join(".schist", "tmp") + path.sep;

type RenameCall = { from: string; to: string };
let renameCalls: RenameCall[] = [];
// Error code to raise for renames out of the staging directory, or undefined.
let stagingRenameError: string | undefined;
// Error code to raise for renames out of the note's own directory, or undefined.
let fallbackRenameError: string | undefined;
// Only the fallback rename onto this target is failed.
let fallbackRenameTarget: string | undefined;

jest.unstable_mockModule("fs/promises", () => ({
  ...realFs,
  rename: async (...args: Parameters<typeof realFs.rename>) => {
    const from = String(args[0]);
    renameCalls.push({ from, to: String(args[1]) });
    const to = String(args[1]);
    const code = from.includes(STAGING_MARK)
      ? stagingRenameError
      : to === fallbackRenameTarget ? fallbackRenameError : undefined;
    if (code !== undefined) throw Object.assign(new Error(`injected ${code}`), { code });
    return realFs.rename(...args);
  },
}));

const { writeNote, updateNote } = await import("../src/git-writer.js");

async function makeTempVault(): Promise<string> {
  const dir = await realFs.mkdtemp(path.join(os.tmpdir(), "schist-exdev-test-"));
  createdDirs.add(dir);
  await execFile("git", ["init"], { cwd: dir });
  await execFile("git", ["config", "user.email", "test@test.com"], { cwd: dir });
  await execFile("git", ["config", "user.name", "Test"], { cwd: dir });
  await realFs.writeFile(path.join(dir, "schist.yaml"), "name: test\nwrite_branch: drafts\n");
  // Runtime state (the vault write lock, staged temps) lives in .schist/.
  await realFs.writeFile(path.join(dir, ".gitignore"), ".schist/\n");
  await execFile("git", ["add", "."], { cwd: dir });
  await execFile("git", ["commit", "-m", "init"], { cwd: dir });
  return dir;
}

async function tmpShaped(dir: string): Promise<string[]> {
  return (await realFs.readdir(dir).catch(() => [] as string[])).filter((n) => n.endsWith(".tmp"));
}

beforeEach(() => {
  renameCalls = [];
  stagingRenameError = undefined;
  fallbackRenameError = undefined;
  fallbackRenameTarget = undefined;
});

afterEach(() => {
  stagingRenameError = undefined;
  fallbackRenameError = undefined;
});

afterAll(async () => {
  for (const dir of createdDirs) await realFs.rm(dir, { recursive: true, force: true });
});

describe("atomicWriteFile cross-device fallback (#456)", () => {
  test("EXDEV from the staging rename retries in the note's own directory and the write succeeds", async () => {
    const vault = await makeTempVault();
    stagingRenameError = "EXDEV";
    const result = await writeNote(vault, "notes/exdev.md", "---\ntitle: Exdev\n---\nbody\n", "exdev", "tester");

    expect(result).toMatchObject({ path: "notes/exdev.md", committed: true });
    expect(await realFs.readFile(path.join(vault, "notes", "exdev.md"), "utf-8")).toContain("body");
    // Two attempts: staging first, then a temp beside the note.
    const ours = renameCalls.filter((c) => c.to === path.join(vault, "notes", "exdev.md"));
    expect(ours).toHaveLength(2);
    expect(ours[0].from).toContain(STAGING_MARK);
    expect(path.dirname(ours[1].from)).toBe(path.join(vault, "notes"));
    // The failed attempt's temp is gone and the fallback's was renamed away.
    expect(await tmpShaped(path.join(vault, ".schist", "tmp"))).toEqual([]);
    expect(await tmpShaped(path.join(vault, "notes"))).toEqual([]);
    // Nothing stray was left for the next sync to commit.
    expect((await execFile("git", ["status", "--porcelain"], { cwd: vault })).stdout).toBe("");
  }, 60_000);

  test("the fallback also covers an update of an existing note", async () => {
    const vault = await makeTempVault();
    await writeNote(vault, "notes/up.md", "---\ntitle: Up\n---\nv1\n", "up", "tester");
    stagingRenameError = "EXDEV";
    await updateNote(vault, "notes/up.md", "up", "tester", () => "---\ntitle: Up\n---\nv2\n");
    expect(await realFs.readFile(path.join(vault, "notes", "up.md"), "utf-8")).toContain("v2");
    expect(await tmpShaped(path.join(vault, "notes"))).toEqual([]);
  }, 60_000);

  test("a non-EXDEV staging error propagates, makes no second attempt and leaves no temp", async () => {
    const vault = await makeTempVault();
    stagingRenameError = "EACCES";
    await expect(
      writeNote(vault, "notes/denied.md", "---\ntitle: Denied\n---\nbody\n", "denied", "tester"),
    ).rejects.toMatchObject({ code: "EACCES" });

    const ours = renameCalls.filter((c) => c.to === path.join(vault, "notes", "denied.md"));
    expect(ours).toHaveLength(1);
    expect(ours[0].from).toContain(STAGING_MARK);
    await expect(realFs.access(path.join(vault, "notes", "denied.md"))).rejects.toThrow();
    expect(await tmpShaped(path.join(vault, ".schist", "tmp"))).toEqual([]);
    expect(await tmpShaped(path.join(vault, "notes"))).toEqual([]);
  }, 60_000);

  test("an error in the fallback attempt itself propagates and leaves no temp", async () => {
    const vault = await makeTempVault();
    stagingRenameError = "EXDEV";
    fallbackRenameError = "ENOSPC";
    fallbackRenameTarget = path.join(vault, "notes", "full.md");
    await expect(
      writeNote(vault, "notes/full.md", "---\ntitle: Full\n---\nbody\n", "full", "tester"),
    ).rejects.toMatchObject({ code: "ENOSPC" });
    await expect(realFs.access(path.join(vault, "notes", "full.md"))).rejects.toThrow();
    expect(await tmpShaped(path.join(vault, ".schist", "tmp"))).toEqual([]);
    expect(await tmpShaped(path.join(vault, "notes"))).toEqual([]);
  }, 60_000);
});
