// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import * as fs from "fs/promises";
import * as os from "os";
import * as path from "path";
import { execFile as execFileCb } from "child_process";
import { promisify } from "util";

// Shared by the spoke sync tests that put a stub `schist` first on PATH and
// read back the argv the server sent.

const execFile = promisify(execFileCb);
export const createdDirs = new Set<string>();

export async function makeSpokeVault(): Promise<string> {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), "schist-spoke-fallback-"));
  createdDirs.add(dir);
  await execFile("git", ["init"], { cwd: dir });
  await execFile("git", ["config", "user.email", "test@test.com"], { cwd: dir });
  await execFile("git", ["config", "user.name", "Test"], { cwd: dir });
  await fs.writeFile(path.join(dir, "schist.yaml"), "name: Test Vault\nwrite_branch: drafts\n");
  await fs.writeFile(path.join(dir, ".gitignore"), ".schist/\n");
  await execFile("git", ["add", "."], { cwd: dir });
  await execFile("git", ["commit", "-m", "init"], { cwd: dir });
  await fs.mkdir(path.join(dir, ".schist"), { recursive: true });
  await fs.writeFile(
    path.join(dir, ".schist", "spoke.yaml"),
    "hub: file:///nonexistent\nidentity: test\nscope: notes\n",
  );
  return dir;
}

/** Put a stub `schist` with the given shell body first on PATH; returns the argv log path. */
export async function installStub(vault: string, body: string): Promise<{ log: string; restore: () => Promise<void> }> {
  const log = path.join(vault, ".schist", "argv-log");
  const stubDir = await fs.mkdtemp(path.join(os.tmpdir(), "stub-schist-"));
  createdDirs.add(stubDir);
  await fs.writeFile(path.join(stubDir, "schist"), `#!/bin/sh\necho "$@" >> "${log}"\n${body}\n`, { mode: 0o755 });
  const origPath = process.env.PATH;
  // schistCliBin() prefers SCHIST_BIN; an exported value would bypass the stub.
  const origBin = process.env.SCHIST_BIN;
  delete process.env.SCHIST_BIN;
  process.env.PATH = `${stubDir}:${origPath}`;
  return {
    log,
    restore: async () => {
      process.env.PATH = origPath;
      if (origBin === undefined) delete process.env.SCHIST_BIN;
      else process.env.SCHIST_BIN = origBin;
      await fs.rm(stubDir, { recursive: true, force: true });
    },
  };
}

export async function readLines(file: string): Promise<string[]> {
  return (await fs.readFile(file, "utf-8").catch(() => "")).trim().split("\n").filter(Boolean);
}

/** Remove every directory the helpers created. */
export async function cleanupCreatedDirs(): Promise<void> {
  for (const dir of createdDirs) await fs.rm(dir, { recursive: true, force: true });
}
