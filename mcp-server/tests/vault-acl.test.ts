// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { describe, expect, test, beforeEach, afterEach, afterAll, jest } from "@jest/globals";
import * as fs from "fs/promises";
import * as os from "os";
import { readdirSync, readFileSync as readFileSyncForFixtures } from "fs";
import { join as pathJoin, dirname as pathDirname } from "path";
import { fileURLToPath } from "url";
import { scopeMatches, canWrite, resolveAclIdentity, type VaultAcl, loadVaultAcl, deriveScope, isAgentFile, canWritePath } from "../src/vault-acl.js";

// Fixtures live at <repo>/cli/schist/acl-fixtures/. The test file is at
// <repo>/mcp-server/tests/vault-acl.test.ts → walk up two directories.
const FIXTURES_DIR_TS = pathJoin(
  pathDirname(fileURLToPath(import.meta.url)),
  "..",
  "..",
  "cli",
  "schist",
  "acl-fixtures",
);

describe("scopeMatches", () => {
  test("exact match returns true", () => {
    expect(scopeMatches(["notes"], "notes")).toBe(true);
  });
  test("wildcard matches anything", () => {
    expect(scopeMatches(["*"], "anything")).toBe(true);
    expect(scopeMatches(["*"], "")).toBe(true);
  });
  test("parent grants child via slash", () => {
    expect(scopeMatches(["projects"], "projects/foo")).toBe(true);
    expect(scopeMatches(["projects"], "projects/foo/bar")).toBe(true);
  });
  test("prefix without slash boundary does NOT match", () => {
    // 'research' does not grant 'researchx'
    expect(scopeMatches(["research"], "researchx")).toBe(false);
  });
  test("empty allowed array returns false", () => {
    expect(scopeMatches([], "notes")).toBe(false);
  });
  test("no match in non-empty list returns false", () => {
    expect(scopeMatches(["notes", "papers"], "logs")).toBe(false);
  });
});

describe("canWrite", () => {
  const acl: VaultAcl = {
    access: {
      alice: { read: ["*"], write: ["notes", "papers"] },
      admin: { read: ["*"], write: ["*"] },
    },
  };

  test("granted scope returns true", () => {
    expect(canWrite(acl, "alice", "notes")).toBe(true);
  });
  test("ungranted scope returns false", () => {
    expect(canWrite(acl, "alice", "logs")).toBe(false);
  });
  test("unknown identity returns false", () => {
    expect(canWrite(acl, "carol", "notes")).toBe(false);
  });
  test("wildcard write grants every scope", () => {
    expect(canWrite(acl, "admin", "anything")).toBe(true);
    expect(canWrite(acl, "admin", "")).toBe(true);
  });
});

describe("agent-instruction files", () => {
  const cases = JSON.parse(
    readFileSyncForFixtures(pathJoin(FIXTURES_DIR_TS, "agent-files.cases.json"), "utf-8"),
  ) as { path: string; agentFile: boolean }[];

  test.each(cases)("$path", (c) => {
    expect(isAgentFile(c.path)).toBe(c.agentFile);
  });

  test("only a wildcard writer may change one outside shared/skills", () => {
    const acl: VaultAcl = {
      access: {
        alice: { read: ["*"], write: ["notes", "shared/skills"] },
        admin: { read: ["*"], write: ["*"] },
      },
    };
    expect(canWritePath(acl, "alice", "notes/CLAUDE.md")).toBe(false);
    expect(canWritePath(acl, "alice", "notes/a.md")).toBe(true);
    expect(canWritePath(acl, "alice", "papers/a.md")).toBe(false);
    expect(canWritePath(acl, "alice", "shared/skills/CLAUDE.md")).toBe(true);
    expect(canWritePath(acl, "admin", "notes/CLAUDE.md")).toBe(true);
    expect(canWritePath(acl, "carol", "notes/CLAUDE.md")).toBe(false);
  });
});

describe("resolveAclIdentity", () => {
  // Mirrors cli/schist/pre_receive.py:resolve_identity precedence:
  // SCHIST_IDENTITY -> GL_USER -> fallback. Save/restore env so cases are
  // hermetic regardless of the ambient identity on a dev box.
  let savedIdentity: string | undefined;
  let savedGlUser: string | undefined;
  beforeEach(() => {
    savedIdentity = process.env.SCHIST_IDENTITY;
    savedGlUser = process.env.GL_USER;
    delete process.env.SCHIST_IDENTITY;
    delete process.env.GL_USER;
  });
  afterEach(() => {
    if (savedIdentity === undefined) delete process.env.SCHIST_IDENTITY;
    else process.env.SCHIST_IDENTITY = savedIdentity;
    if (savedGlUser === undefined) delete process.env.GL_USER;
    else process.env.GL_USER = savedGlUser;
  });

  type IdentityCase = {
    name: string;
    env: Record<string, string>;
    fallback: string;
    mcpIdentity: string;
  };

  const identityCases = JSON.parse(
    readFileSyncForFixtures(
      pathJoin(FIXTURES_DIR_TS, "identity-resolution.cases.json"),
      "utf-8",
    ),
  ) as IdentityCase[];

  test.each(identityCases)("$name", (c) => {
    for (const [key, value] of Object.entries(c.env)) {
      process.env[key] = value;
    }
    expect(resolveAclIdentity(c.fallback)).toBe(c.mcpIdentity);
  });
});

const tmpDirs: string[] = [];
afterAll(async () => {
  for (const d of tmpDirs) {
    await fs.rm(d, { recursive: true, force: true });
  }
});

async function makeTempVault(vaultYaml: string | null): Promise<string> {
  const dir = await fs.mkdtemp(`${os.tmpdir()}/schist-acl-`);
  tmpDirs.push(dir);
  if (vaultYaml !== null) {
    await fs.writeFile(`${dir}/vault.yaml`, vaultYaml, "utf-8");
  }
  return dir;
}

describe("loadVaultAcl", () => {
  test("returns null when vault.yaml is missing", async () => {
    const dir = await makeTempVault(null);
    expect(loadVaultAcl(dir)).toBeNull();
  });

  test("returns null and logs warning on malformed YAML", async () => {
    const dir = await makeTempVault(":::not yaml:::");
    const warnSpy = jest.spyOn(console, "warn").mockImplementation(() => {});
    expect(loadVaultAcl(dir)).toBeNull();
    expect(warnSpy).toHaveBeenCalled();
    warnSpy.mockRestore();
  });

  test("returns null when 'access' is missing", async () => {
    const dir = await makeTempVault("name: nope\n");
    const warnSpy = jest.spyOn(console, "warn").mockImplementation(() => {});
    expect(loadVaultAcl(dir)).toBeNull();
    expect(warnSpy).toHaveBeenCalled();
    warnSpy.mockRestore();
  });

  test("parses a valid vault.yaml", async () => {
    const dir = await makeTempVault(`
vault_version: 1
name: t
scope_convention: flat
participants: [{name: alice}]
access:
  alice:
    read: ["*"]
    write: [notes, papers]
`);
    const acl = loadVaultAcl(dir);
    expect(acl).not.toBeNull();
    expect(acl!.access.alice.write).toEqual(["notes", "papers"]);
    expect(acl!.access.alice.read).toEqual(["*"]);
  });

  test("coerces non-string write entries defensively", async () => {
    // If vault.yaml has weird types, fall back to empty list rather than crash.
    const dir = await makeTempVault(`
participants:
  - name: alice
access:
  alice:
    read: ["*"]
    write: [notes, 42, null]
`);
    const acl = loadVaultAcl(dir);
    expect(acl).not.toBeNull();
    expect(acl!.access.alice.write).toEqual(["notes", "42", ""]);
  });
});

describe("deriveScope", () => {
  test("top-level file under a directory returns the directory", () => {
    expect(deriveScope("notes/2026-05-28-foo.md")).toBe("notes");
  });
  test("nested directory returns the full parent path", () => {
    expect(deriveScope("projects/foo/2026-05-28-bar.md")).toBe("projects/foo");
  });
  test("deeply nested path", () => {
    expect(deriveScope("projects/foo/sub/2026-05-28-baz.md")).toBe("projects/foo/sub");
  });
  test("root-level file returns empty string", () => {
    expect(deriveScope("vault.yaml")).toBe("");
  });
  test("leading ./ is normalised away", () => {
    expect(deriveScope("./notes/foo.md")).toBe("notes");
  });
  test("trailing slash in input is normalised", () => {
    expect(deriveScope("notes/")).toBe("");
  });
});

interface ParityCase {
  identity: string;
  scope: string;
  canWrite: boolean;
}

describe("vault-acl parity fixtures", () => {
  const yamlFiles = readdirSync(FIXTURES_DIR_TS).filter((f) => f.endsWith(".yaml"));
  // Sanity-check: discover at least the four fixtures from Task 1.
  test("discovers parity fixtures", () => {
    expect(yamlFiles.length).toBeGreaterThanOrEqual(4);
  });

  for (const yamlFile of yamlFiles) {
    const base = yamlFile.replace(/\.yaml$/, "");
    test(`${base}: TS parser matches the fixture contract`, async () => {
      // Build a temp vault containing JUST this fixture as vault.yaml.
      const dir = await fs.mkdtemp(`${os.tmpdir()}/schist-parity-${base}-`);
      tmpDirs.push(dir);
      const yamlBody = readFileSyncForFixtures(pathJoin(FIXTURES_DIR_TS, yamlFile), "utf-8");
      await fs.writeFile(pathJoin(dir, "vault.yaml"), yamlBody, "utf-8");

      const cases: ParityCase[] | { reject?: boolean } = JSON.parse(
        readFileSyncForFixtures(pathJoin(FIXTURES_DIR_TS, `${base}.cases.json`), "utf-8"),
      );

      // Reject fixture: TS must fail open (return null), mirroring acl.py raising ACLError.
      if (!Array.isArray(cases)) {
        const warnSpy = jest.spyOn(console, "warn").mockImplementation(() => {});
        expect(loadVaultAcl(dir)).toBeNull();
        expect(warnSpy).toHaveBeenCalled();
        warnSpy.mockRestore();
        return;
      }

      const acl = loadVaultAcl(dir);
      expect(acl).not.toBeNull();
      for (const c of cases) {
        expect({ ...c, actual: canWrite(acl!, c.identity, c.scope) }).toEqual({
          ...c,
          actual: c.canWrite,
        });
      }
    });
  }
});
