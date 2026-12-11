// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, jest, test } from "@jest/globals";
import * as fs from "fs/promises";
import * as os from "os";
import * as path from "path";
import { execFile as execFileCb } from "child_process";
import { promisify } from "util";
import { fileURLToPath } from "url";
import { writeNote } from "../src/git-writer.js";
import { _resetVaultLockWarningForTests } from "../src/vault-lock.js";
import { localSchistWrapperScript } from "./local-schist-bin.js";

// withLockLossWarning: a commit that finished after the cross-process vault
// lock was lost is on the branch, and the result must say another writer may
// have run. The lock helper is killed from a post-commit hook, so the loss
// happens after the commit exists and before the writer checks the lock again.

const execFile = promisify(execFileCb);
const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const createdDirs = new Set<string>();
let wrapper: string;
const prevBin = process.env.SCHIST_LOCK_BIN;

async function makeTempVault(): Promise<string> {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), "schist-lockloss-"));
  createdDirs.add(dir);
  await execFile("git", ["init"], { cwd: dir });
  await execFile("git", ["config", "user.email", "test@test.com"], { cwd: dir });
  await execFile("git", ["config", "user.name", "Test"], { cwd: dir });
  await fs.writeFile(path.join(dir, "schist.yaml"), "name: test\nwrite_branch: drafts\n");
  await fs.writeFile(path.join(dir, ".gitignore"), ".schist/\n");
  await execFile("git", ["add", "."], { cwd: dir });
  await execFile("git", ["commit", "-m", "init"], { cwd: dir });
  return dir;
}

/** A post-commit hook that SIGKILLs this vault's lock helper and waits until it is gone. */
async function installKillHelperHook(vault: string): Promise<void> {
  const pattern = `--vault ${vault} lock hold`;
  await fs.writeFile(
    path.join(vault, ".git", "hooks", "post-commit"),
    "#!/bin/sh\n" +
    `for pid in $(pgrep -f -- '${pattern}'); do kill -KILL "$pid"; done\n` +
    `i=0; while pgrep -f -- '${pattern}' >/dev/null && [ $i -lt 200 ]; do sleep 0.05; i=$((i+1)); done\n` +
    "sleep 0.2\n",
    { mode: 0o755 },
  );
}

beforeAll(async () => {
  const binDir = await fs.mkdtemp(path.join(os.tmpdir(), "schist-lockbin-"));
  createdDirs.add(binDir);
  wrapper = path.join(binDir, "schist");
  await fs.writeFile(wrapper, localSchistWrapperScript(repoRoot), { mode: 0o755 });
  process.env.SCHIST_LOCK_BIN = wrapper;
});

afterAll(async () => {
  if (prevBin === undefined) delete process.env.SCHIST_LOCK_BIN;
  else process.env.SCHIST_LOCK_BIN = prevBin;
  for (const dir of createdDirs) await fs.rm(dir, { recursive: true, force: true });
});

// A test that fell back to the lock-less path would pass for the wrong reason.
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

describe("withLockLossWarning (#740)", () => {
  test("a lock lost after the commit lands is reported in commitWarning, and the commit stays", async () => {
    const vault = await makeTempVault();
    await installKillHelperHook(vault);
    const result = await writeNote(vault, "notes/after.md", "---\ntitle: After\n---\nbody\n", "after", "tester");
    expect(result).toMatchObject({ path: "notes/after.md", committed: true });
    expect(result.commitWarning).toMatch(/^committed, but vault write lock lost \(helper exited: killed by SIGKILL\) before the commit finished/);
    expect(result.commitWarning).toContain("check sync_status");
    const { stdout } = await execFile("git", ["log", "-1", "--format=%s"], { cwd: vault });
    expect(stdout.trim()).toMatch(/write after/);
    expect(await fs.readFile(path.join(vault, "notes", "after.md"), "utf-8")).toContain("body");
  }, 120_000);

  test("a lock still held at the end leaves the result without a warning", async () => {
    // Control: the same write with no hook must not carry a commitWarning, so
    // the test above fails on the warning and not on something every write has.
    const vault = await makeTempVault();
    const result = await writeNote(vault, "notes/held.md", "---\ntitle: Held\n---\nbody\n", "held", "tester");
    expect(result).toMatchObject({ committed: true });
    expect(result.commitWarning).toBeUndefined();
  }, 120_000);
});
