// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * create_concept consults vault.yaml's access map for the fixed scope
 * `concepts` (#155 pipeline: loadVaultAcl, deriveScope, resolveAclIdentity,
 * canWrite). create_note and add_connection have ACL describe blocks in
 * tools.test.ts; this file gives create_concept the same grant/deny coverage.
 */
import * as fs from "fs/promises";
import * as path from "path";
import * as os from "os";
import { execFile as execFileCb } from "child_process";
import { promisify } from "util";
import { loadVaultConfig, create_concept } from "../src/tools.js";

const execFile = promisify(execFileCb);
const TEST_AGENT = "test-agent";
const createdDirs = new Set<string>();

async function headOf(vault: string): Promise<string> {
  return (await execFile("git", ["rev-parse", "HEAD"], { cwd: vault })).stdout;
}

async function makeConceptAclVault(identity: string, writeGrants: string[]): Promise<string> {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), "schist-concept-acl-"));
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
  const grantList = writeGrants.map((g) => `"${g}"`).join(", ");
  await fs.writeFile(
    path.join(dir, "vault.yaml"),
    [
      "vault_version: 1",
      "name: test-acl-vault",
      "scope_convention: flat",
      "participants:",
      `  - name: ${identity}`,
      "    type: spoke",
      "    default_scope: global",
      "access:",
      `  ${identity}:`,
      '    read: ["*"]',
      `    write: [${grantList}]`,
      "",
    ].join("\n"),
  );
  await execFile("git", ["add", "."], { cwd: dir });
  await execFile("git", ["commit", "-m", "init"], { cwd: dir });
  return dir;
}

describe("create_concept ACL enforcement (#155)", () => {
  const saved: Record<string, string | undefined> = {};
  beforeAll(() => {
    // resolveAclIdentity prefers SCHIST_IDENTITY, then GL_USER, then the
    // owner. Clear ambient machine identity so these tests pin the owner path.
    for (const k of ["SCHIST_IDENTITY", "GL_USER", "SCHIST_AGENT_ID", "SCHIST_INGEST_BIN"]) {
      saved[k] = process.env[k];
      delete process.env[k];
    }
    process.env.SCHIST_AGENT_ID = TEST_AGENT;
    // The ingester runs un-awaited and could write into .schist while the
    // temp vault is removed; this suite does not test ingestion.
    process.env.SCHIST_INGEST_BIN = "true";
  });
  afterAll(async () => {
    for (const [k, v] of Object.entries(saved)) {
      if (v === undefined) delete process.env[k];
      else process.env[k] = v;
    }
    for (const dir of createdDirs) await fs.rm(dir, { recursive: true, force: true });
  });

  test("a write grant on concepts allows create_concept", async () => {
    const vault = await makeConceptAclVault(TEST_AGENT, ["concepts"]);
    const config = await loadVaultConfig(vault);
    const result = (await create_concept(
      vault,
      { owner: TEST_AGENT, slug: "acl-probe", title: "ACL Probe", body: "" },
      config,
    )) as { id?: string; error?: string };
    expect(result.error).toBeUndefined();
    expect(result.id).toBe("concepts/acl-probe.md");
    await expect(fs.access(path.join(vault, "concepts", "acl-probe.md"))).resolves.toBeUndefined();
  }, 30000);

  test("a grant on another directory returns ACL_DENIED and writes nothing", async () => {
    const vault = await makeConceptAclVault(TEST_AGENT, ["notes"]);
    const config = await loadVaultConfig(vault);
    const head = await headOf(vault);
    const result = (await create_concept(
      vault,
      { owner: TEST_AGENT, slug: "acl-probe", title: "ACL Probe", body: "" },
      config,
    )) as { error: string; message: string };
    expect(result.error).toBe("ACL_DENIED");
    expect(result.message).toMatch(/concepts/);
    expect(result.message).toContain(TEST_AGENT);
    await expect(fs.access(path.join(vault, "concepts"))).rejects.toMatchObject({ code: "ENOENT" });
    expect(await headOf(vault)).toBe(head);
  }, 30000);

  test("a slug that names an agent-instruction file is refused before the commit", async () => {
    const vault = await makeConceptAclVault(TEST_AGENT, ["concepts"]);
    const config = await loadVaultConfig(vault);
    const head = await headOf(vault);
    const result = (await create_concept(
      vault,
      { owner: TEST_AGENT, slug: "claude", title: "Claude", body: "" },
      config,
    )) as { error: string; message: string };
    expect(result.error).toBe("ACL_DENIED");
    expect(result.message).toContain("concepts/claude.md");
    expect(result.message).toContain("Use another name");
    expect(await headOf(vault)).toBe(head);
  }, 30000);

  test("an identity absent from the access map returns ACL_DENIED", async () => {
    const vault = await makeConceptAclVault("other-agent", ["concepts"]);
    const config = await loadVaultConfig(vault);
    const head = await headOf(vault);
    const result = (await create_concept(
      vault,
      { owner: TEST_AGENT, slug: "acl-probe", title: "ACL Probe", body: "" },
      config,
    )) as { error: string };
    expect(result.error).toBe("ACL_DENIED");
    await expect(fs.access(path.join(vault, "concepts"))).rejects.toMatchObject({ code: "ENOENT" });
    expect(await headOf(vault)).toBe(head);
  }, 30000);

  test("SCHIST_IDENTITY, not the owner, decides the ACL identity", async () => {
    const vault = await makeConceptAclVault("machine-id", ["concepts"]);
    const config = await loadVaultConfig(vault);
    process.env.SCHIST_IDENTITY = "machine-id";
    try {
      const result = (await create_concept(
        vault,
        { owner: TEST_AGENT, slug: "by-machine", title: "By Machine", body: "" },
        config,
      )) as { id?: string; error?: string };
      expect(result.error).toBeUndefined();
      expect(result.id).toBe("concepts/by-machine.md");
    } finally {
      delete process.env.SCHIST_IDENTITY;
    }
  }, 30000);
});
