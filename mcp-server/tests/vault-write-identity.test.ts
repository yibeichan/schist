// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * #63 — vault-write tools (create_note, create_concept, add_connection) must call
 * validateOwner on each call AND stamp the validated identity onto
 * frontmatter (source_agent) + the git commit message.
 *
 * Tests in tools.test.ts exercise the happy path with a single fixed identity
 * via a process-level SCHIST_AGENT_ID. Here we cover:
 *   1. Missing/empty owner → CONFIG/VALIDATION error
 *   2. Owner not in allowlist → VALIDATION error
 *   3. Valid owner → propagates to source_agent frontmatter + commit message
 */
import * as fs from "fs/promises";
import * as path from "path";
import * as os from "os";
import { execFile as execFileCb } from "child_process";
import { promisify } from "util";
import {
  loadVaultConfig,
  create_note,
  add_connection,
  create_concept,
} from "../src/tools.js";

const execFile = promisify(execFileCb);

const createdDirs = new Set<string>();
const originalIngestBin = process.env.SCHIST_INGEST_BIN;

async function makeTempVault(extraYaml = ""): Promise<string> {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), "schist-vw-identity-"));
  createdDirs.add(dir);
  await execFile("git", ["init"], { cwd: dir });
  await execFile("git", ["config", "user.email", "test@test.com"], { cwd: dir });
  await execFile("git", ["config", "user.name", "Test"], { cwd: dir });
  const yaml = [
    "name: Test Vault",
    "write_branch: drafts",
    "directories:",
    "  - notes",
    "  - concepts",
    "statuses:",
    "  - draft",
    "connection_types:",
    "  - related",
    extraYaml,
  ]
    .filter(Boolean)
    .join("\n") + "\n";
  await fs.writeFile(path.join(dir, "schist.yaml"), yaml);
  await execFile("git", ["add", "."], { cwd: dir });
  await execFile("git", ["commit", "-m", "init"], { cwd: dir });
  return dir;
}

describe("#63 vault-write identity enforcement", () => {
  afterAll(async () => {
    for (const dir of createdDirs) {
      await fs.rm(dir, { recursive: true, force: true });
    }
    if (originalIngestBin === undefined) delete process.env.SCHIST_INGEST_BIN;
    else process.env.SCHIST_INGEST_BIN = originalIngestBin;
  });

  beforeEach(() => {
    // This suite tests identity and attribution, not ingestion. The real
    // ingester runs un-awaited and can write into .schist while afterAll
    // removes the temp vault, intermittently failing cleanup with ENOTEMPTY.
    process.env.SCHIST_INGEST_BIN = "true";
    delete process.env.SCHIST_AGENT_ID;
    delete process.env.SCHIST_ALLOWED_AGENTS;
  });
  afterEach(() => {
    delete process.env.SCHIST_AGENT_ID;
    delete process.env.SCHIST_ALLOWED_AGENTS;
  });

  // -------------------------------------------------------------------------
  // CONFIG_ERROR when no identity env is set (regardless of args.owner)
  // -------------------------------------------------------------------------

  describe("CONFIG_ERROR when neither SCHIST_AGENT_ID nor SCHIST_ALLOWED_AGENTS is set", () => {
    test("create_note returns CONFIG_ERROR", async () => {
      const vault = await makeTempVault();
      const config = await loadVaultConfig(vault);
      const result = (await create_note(
        vault,
        { owner: "anything", title: "X", body: "y" },
        config,
      )) as { error: string; message: string };
      expect(result.error).toBe("CONFIG_ERROR");
      expect(result.message).toMatch(/SCHIST_AGENT_ID or SCHIST_ALLOWED_AGENTS/);
    });

    test("create_concept returns CONFIG_ERROR", async () => {
      const vault = await makeTempVault();
      const config = await loadVaultConfig(vault);
      const result = (await create_concept(
        vault,
        { owner: "anything", slug: "foo", title: "Foo", body: "" },
        config,
      )) as { error: string; message: string };
      expect(result.error).toBe("CONFIG_ERROR");
      expect(result.message).toMatch(/SCHIST_AGENT_ID or SCHIST_ALLOWED_AGENTS/);
      await expect(fs.access(path.join(vault, "concepts"))).rejects.toMatchObject({ code: "ENOENT" });
    }, 30000);

    test("add_connection returns CONFIG_ERROR", async () => {
      const vault = await makeTempVault();
      const config = await loadVaultConfig(vault);
      const result = (await add_connection(vault, {
        owner: "anything",
        source: "notes/missing.md",
        target: "t",
        type: "related",
      }, config)) as { error: string; message: string };
      expect(result.error).toBe("CONFIG_ERROR");
    });
  });

  // -------------------------------------------------------------------------
  // VALIDATION_ERROR when owner doesn't match env (single-agent mode)
  // -------------------------------------------------------------------------

  describe("VALIDATION_ERROR when owner does not match SCHIST_AGENT_ID", () => {
    test("create_note rejects mismatched owner", async () => {
      process.env.SCHIST_AGENT_ID = "octopus";
      const vault = await makeTempVault();
      const config = await loadVaultConfig(vault);
      const result = (await create_note(
        vault,
        { owner: "atwood", title: "X", body: "y" },
        config,
      )) as { error: string; message: string };
      expect(result.error).toBe("VALIDATION_ERROR");
      expect(result.message).toMatch(/Owner 'atwood' does not match SCHIST_AGENT_ID 'octopus'/);
    });

    test("create_concept rejects mismatched owner and writes nothing", async () => {
      process.env.SCHIST_AGENT_ID = "octopus";
      const vault = await makeTempVault();
      const config = await loadVaultConfig(vault);
      const result = (await create_concept(
        vault,
        { owner: "atwood", slug: "foo", title: "Foo", body: "" },
        config,
      )) as { error: string; message: string };
      expect(result.error).toBe("VALIDATION_ERROR");
      expect(result.message).toMatch(/Owner 'atwood' does not match SCHIST_AGENT_ID 'octopus'/);
      await expect(fs.access(path.join(vault, "concepts"))).rejects.toMatchObject({ code: "ENOENT" });
    }, 30000);

    test("add_connection rejects mismatched owner before doing any IO", async () => {
      // No source note exists; if identity gate runs first we get VALIDATION_ERROR,
      // not NOT_FOUND. This proves the gate fires before vault reads.
      process.env.SCHIST_AGENT_ID = "octopus";
      const vault = await makeTempVault();
      const config = await loadVaultConfig(vault);
      const result = (await add_connection(vault, {
        owner: "atwood",
        source: "notes/never-existed.md",
        target: "t",
        type: "related",
      }, config)) as { error: string; message: string };
      expect(result.error).toBe("VALIDATION_ERROR");
    });

    test("empty-string owner is rejected (single-agent mode)", async () => {
      process.env.SCHIST_AGENT_ID = "octopus";
      const vault = await makeTempVault();
      const config = await loadVaultConfig(vault);
      const result = (await create_note(
        vault,
        { owner: "", title: "X", body: "y" },
        config,
      )) as { error: string };
      expect(result.error).toBe("VALIDATION_ERROR");
    });

    test("whitespace-only owner is rejected (allowlist mode)", async () => {
      // allowedAgents.split(",").map(trim).filter(Boolean) drops empty entries,
      // so a whitespace-only owner is never in the allowlist.
      process.env.SCHIST_ALLOWED_AGENTS = "octopus,atwood";
      const vault = await makeTempVault();
      const config = await loadVaultConfig(vault);
      const result = (await create_note(
        vault,
        { owner: "   ", title: "X", body: "y" },
        config,
      )) as { error: string };
      expect(result.error).toBe("VALIDATION_ERROR");
    });

    test("padded owner is accepted; canonical form stamped on both frontmatter and commit", async () => {
      // End-to-end of the #131 review-time trim-symmetry fix: caller sends
      // "atwood " (trailing space), validateOwner canonicalizes to "atwood",
      // and both source_agent and the commit subject store "atwood" (NOT
      // "atwood "). Without canonicalization the agent's writes would
      // silently split across two distinct owner keys in the side tables.
      process.env.SCHIST_ALLOWED_AGENTS = "octopus,atwood";
      const vault = await makeTempVault();
      const config = await loadVaultConfig(vault);
      const result = (await create_note(
        vault,
        { owner: "atwood ", title: "Padded owner", body: "body" },
        config,
      )) as { path: string; commitSha: string };
      expect(result.commitSha).toBeDefined();

      const content = await fs.readFile(path.join(vault, result.path), "utf-8");
      // The YAML line must be exactly `source_agent: atwood` with no inner
      // whitespace bracketed by the trailing space the caller sent. The
      // `$` in multiline mode matches end-of-line, so trailing-space-then-
      // newline would fail the assertion.
      expect(content).toMatch(/^source_agent: atwood$/m);

      const { stdout } = await execFile("git", ["log", "-1", "--format=%s"], { cwd: vault });
      // git's `--format=%s` strips trailing newline but not interior ones;
      // an end-anchored `— by atwood` proves no padding leaked through.
      expect(stdout.trim()).toMatch(/— by atwood$/);
    });
  });

  // -------------------------------------------------------------------------
  // Allowlist mode — multi-agent shared MCP deployment
  // -------------------------------------------------------------------------

  describe("allowlist mode (SCHIST_ALLOWED_AGENTS)", () => {
    test("create_note accepts an allowlisted owner and stamps source_agent", async () => {
      process.env.SCHIST_ALLOWED_AGENTS = "octopus,atwood,eleven";
      const vault = await makeTempVault();
      const config = await loadVaultConfig(vault);
      const result = (await create_note(
        vault,
        { owner: "atwood", title: "Note by atwood", body: "body" },
        config,
      )) as { id: string; path: string; commitSha: string };
      expect(result.commitSha).toBeDefined();

      const content = await fs.readFile(path.join(vault, result.path), "utf-8");
      expect(content).toMatch(/^source_agent:\s*atwood$/m);

      // Commit message includes the agent — git log subject of HEAD.
      const { stdout } = await execFile("git", ["log", "-1", "--format=%s"], { cwd: vault });
      expect(stdout.trim()).toMatch(/^feat\(schist\): write Note by atwood — by atwood$/);
    });

    test("source_agent frontmatter matches the agent in the commit subject", async () => {
      // Defense-in-depth: validateOwner currently demands exact env match,
      // so the value stamped on `source_agent: <owner>` and the value
      // following "— by " in the commit subject MUST be identical. If a
      // future refactor weakens validateOwner (e.g. case-insensitive match,
      // trim-on-accept), this test fires before silent attribution drift
      // makes it into a release.
      process.env.SCHIST_ALLOWED_AGENTS = "octopus,atwood";
      const vault = await makeTempVault();
      const config = await loadVaultConfig(vault);
      const result = (await create_note(
        vault,
        { owner: "atwood", title: "Sync check", body: "body" },
        config,
      )) as { path: string };

      const content = await fs.readFile(path.join(vault, result.path), "utf-8");
      const sourceAgentMatch = content.match(/^source_agent:\s*(.+)$/m);
      expect(sourceAgentMatch).not.toBeNull();
      const sourceAgent = sourceAgentMatch![1].trim();

      const { stdout } = await execFile("git", ["log", "-1", "--format=%s"], { cwd: vault });
      const commitMatch = stdout.trim().match(/— by (.+)$/);
      expect(commitMatch).not.toBeNull();
      const commitOwner = commitMatch![1].trim();

      expect(sourceAgent).toBe(commitOwner);
    });

    test("create_concept stamps source_agent and the commit subject with the validated agent", async () => {
      process.env.SCHIST_ALLOWED_AGENTS = "octopus,atwood";
      const vault = await makeTempVault();
      const config = await loadVaultConfig(vault);
      const result = (await create_concept(
        vault,
        { owner: "atwood ", slug: "stamped", title: "Stamped", body: "A definition." },
        config,
      )) as { id: string; commitSha: string };
      expect(result.id).toBe("concepts/stamped.md");
      expect(result.commitSha).toBeDefined();

      const content = await fs.readFile(path.join(vault, result.id), "utf-8");
      expect(content).toMatch(/^source_agent: atwood$/m);
      const { stdout } = await execFile("git", ["log", "-1", "--format=%s"], { cwd: vault });
      expect(stdout.trim()).toMatch(/^feat\(schist\): write Stamped — by atwood$/);
    }, 30000);

    test("create_concept rejects an owner outside the allowlist", async () => {
      process.env.SCHIST_ALLOWED_AGENTS = "octopus,eleven";
      const vault = await makeTempVault();
      const config = await loadVaultConfig(vault);
      const result = (await create_concept(
        vault,
        { owner: "atwood", slug: "foo", title: "Foo", body: "" },
        config,
      )) as { error: string; message: string };
      expect(result.error).toBe("VALIDATION_ERROR");
      expect(result.message).toMatch(/'atwood' not in SCHIST_ALLOWED_AGENTS/);
    }, 30000);

    test("create_note rejects an owner outside the allowlist", async () => {
      process.env.SCHIST_ALLOWED_AGENTS = "octopus,eleven";
      const vault = await makeTempVault();
      const config = await loadVaultConfig(vault);
      const result = (await create_note(
        vault,
        { owner: "atwood", title: "X", body: "y" },
        config,
      )) as { error: string; message: string };
      expect(result.error).toBe("VALIDATION_ERROR");
      expect(result.message).toMatch(/'atwood' not in SCHIST_ALLOWED_AGENTS/);
    });

    test("add_connection stamps commit message with the validated agent", async () => {
      process.env.SCHIST_ALLOWED_AGENTS = "octopus,atwood";
      const vault = await makeTempVault();
      const config = await loadVaultConfig(vault);

      // Seed a source note as octopus...
      const seed = (await create_note(
        vault,
        { owner: "octopus", title: "Seed", body: "body" },
        config,
      )) as { path: string };

      // ...then have atwood add a connection. Both commits should attribute
      // to the agent that made them — i.e. the connection commit must say
      // "by atwood", not "by octopus".
      await add_connection(vault, {
        owner: "atwood",
        source: seed.path,
        target: "some-target",
        type: "related",
      }, config);

      const { stdout } = await execFile("git", ["log", "-2", "--format=%s"], { cwd: vault });
      const subjects = stdout.trim().split("\n");
      expect(subjects[0]).toMatch(/^feat\(schist\): write .* — by atwood$/);
      expect(subjects[1]).toMatch(/^feat\(schist\): write Seed — by octopus$/);
    });
  });
});
