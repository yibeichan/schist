// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

// Shared fixture for the write-tool integration tests: a git-backed temp vault
// with notes and concepts directories, and the identity env the tools require.
import * as fs from "fs/promises";
import * as path from "path";
import * as os from "os";
import { execFile as execFileCb } from "child_process";
import { promisify } from "util";

export const execFile = promisify(execFileCb);
export const TEST_AGENT = "test-agent";

const createdDirs = new Set<string>();
const savedEnv: Record<string, string | undefined> = {};

/** Set the identity env and stub ingestion (the real ingester runs un-awaited
 * and can write into .schist while the temp vault is being removed). */
export function useWriteToolEnv(): void {
  beforeAll(() => {
    for (const k of ["SCHIST_AGENT_ID", "SCHIST_ALLOWED_AGENTS", "SCHIST_INGEST_BIN", "SCHIST_IDENTITY", "GL_USER"]) {
      savedEnv[k] = process.env[k];
    }
    delete process.env.SCHIST_ALLOWED_AGENTS;
    delete process.env.SCHIST_IDENTITY;
    delete process.env.GL_USER;
    process.env.SCHIST_AGENT_ID = TEST_AGENT;
    process.env.SCHIST_INGEST_BIN = "true";
  });
  afterAll(async () => {
    for (const [k, v] of Object.entries(savedEnv)) {
      if (v === undefined) delete process.env[k];
      else process.env[k] = v;
    }
    for (const dir of createdDirs) await fs.rm(dir, { recursive: true, force: true });
  });
}

export async function makeVault(): Promise<string> {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), "schist-write-tools-"));
  createdDirs.add(dir);
  await execFile("git", ["init"], { cwd: dir });
  await execFile("git", ["config", "user.email", "test@test.com"], { cwd: dir });
  await execFile("git", ["config", "user.name", "Test"], { cwd: dir });
  await fs.writeFile(
    path.join(dir, "schist.yaml"),
    [
      "name: Test Vault",
      "write_branch: drafts",
      "directories:",
      "  - notes",
      "  - concepts",
      "statuses:",
      "  - draft",
      "connection_types:",
      "  - extends",
      "",
    ].join("\n"),
  );
  await execFile("git", ["add", "."], { cwd: dir });
  await execFile("git", ["commit", "-m", "init"], { cwd: dir });
  return dir;
}

/** Write and commit a note file as it would exist before the tool runs. */
export async function commitNote(vault: string, rel: string, content: string): Promise<string> {
  await fs.mkdir(path.join(vault, path.dirname(rel)), { recursive: true });
  await fs.writeFile(path.join(vault, rel), content, "utf-8");
  await execFile("git", ["add", rel], { cwd: vault });
  await execFile("git", ["commit", "-m", `add ${rel}`], { cwd: vault });
  return rel;
}
