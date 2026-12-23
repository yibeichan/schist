// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { execFileSync } from "child_process";
import * as os from "os";
import * as path from "path";
import * as fs from "fs/promises";
import { fileURLToPath } from "url";
import Ajv from "ajv";
import Database from "better-sqlite3";
import { formatToolResult, OUTPUT_SCHEMAS } from "../src/output-contract.js";
import { get_agent_state } from "../src/tools.js";
import { addMemory, searchMemory, getAgentState, setAgentState, deleteAgentState, addConceptAlias } from "../src/sqlite-reader.js";

// Use a temp DB for each test suite
let tempDir: string;

beforeEach(async () => {
  tempDir = await fs.mkdtemp(path.join(os.tmpdir(), "schist-memory-test-"));
  process.env.SCHIST_MEMORY_DB = path.join(tempDir, "test-memory.db");
  // Clear agent ID — individual tests set it as needed
  delete process.env.SCHIST_AGENT_ID;
  delete process.env.SCHIST_TEAM_OWNER;
});

afterEach(async () => {
  delete process.env.SCHIST_MEMORY_DB;
  delete process.env.SCHIST_AGENT_ID;
  delete process.env.SCHIST_TEAM_OWNER;
  await fs.rm(tempDir, { recursive: true, force: true });
});

// ---------------------------------------------------------------------------
// Helper: add memory with env var set
// ---------------------------------------------------------------------------
function addMemoryAs(owner: string, entry: Omit<Parameters<typeof addMemory>[0], "owner">) {
  const prev = process.env.SCHIST_AGENT_ID;
  process.env.SCHIST_AGENT_ID = owner;
  try {
    return addMemory({ owner, ...entry });
  } finally {
    if (prev === undefined) delete process.env.SCHIST_AGENT_ID;
    else process.env.SCHIST_AGENT_ID = prev;
  }
}

function setStateAs(owner: string, key: string, value: unknown, ttl_hours?: number) {
  const prev = process.env.SCHIST_AGENT_ID;
  process.env.SCHIST_AGENT_ID = owner;
  try {
    return setAgentState(key, value, owner, ttl_hours);
  } finally {
    if (prev === undefined) delete process.env.SCHIST_AGENT_ID;
    else process.env.SCHIST_AGENT_ID = prev;
  }
}

describe("memory DB permissions", () => {
  // Permission bits only: a setgid TMPDIR passes its setgid bit to new directories.
  const mode = async (file: string) => (await fs.stat(file)).mode & 0o777;
  const add = () => addMemoryAs("agent-a", { entry_type: "lesson", content: "x" });
  const cli = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../dist/cli/memory-cli.js");
  let umask: number;
  beforeEach(() => {
    umask = process.umask(0o022);
  });
  afterEach(() => {
    process.umask(umask);
  });

  // The default paths hang off os.homedir(), which a reassigned
  // process.env.HOME does not move under jest, so these run the built CLI.
  const addUnderHome = (home: string, override?: string) => {
    const env: NodeJS.ProcessEnv = { ...process.env, HOME: home, SCHIST_AGENT_ID: "agent-a" };
    delete env.SCHIST_MEMORY_DB;
    if (override !== undefined) env.SCHIST_MEMORY_DB = override;
    execFileSync(process.execPath, [cli, "add-memory", "--agent", "agent-a", "--type", "lesson", "x"], { env });
  };

  it("creates its directories 0700 and a new default DB 0600", async () => {
    addUnderHome(tempDir);
    expect(await mode(path.join(tempDir, ".schist"))).toBe(0o700);
    expect(await mode(path.join(tempDir, ".schist", "memory"))).toBe(0o700);
    expect(await mode(path.join(tempDir, ".schist", "memory", "agent-state.db"))).toBe(0o600);
  });

  it.each([".schist", ".openclaw"])("makes an existing DB under ~/%s owner-only", async (top) => {
    const dir = path.join(tempDir, top, "memory");
    await fs.mkdir(dir, { recursive: true });
    await fs.chmod(dir, 0o755);
    const db = path.join(dir, "agent-state.db");
    new Database(db).close();
    await fs.chmod(db, 0o664);
    addUnderHome(tempDir);
    expect(await mode(db)).toBe(0o600);
    expect(await mode(dir)).toBe(0o755);
  });

  const seed = async (file: string, perms: number) => {
    await fs.mkdir(path.dirname(file), { recursive: true });
    new Database(file).close();
    await fs.chmod(file, perms);
  };

  it.each([
    ["through the home symlink", "alias", "alias"],
    ["spelled by its real path", "alias", "home"],
    ["spelled through a symlink to home", "home", "alias"],
  ])("makes the default DB owner-only when SCHIST_MEMORY_DB names it, %s", async (_name, homeAs, envAs) => {
    const home = path.join(tempDir, "home");
    const db = path.join(home, ".schist", "memory", "agent-state.db");
    await seed(db, 0o644);
    await fs.symlink(home, path.join(tempDir, "alias"));
    const spelled = (name: string) => path.join(tempDir, name);
    addUnderHome(spelled(homeAs), path.join(spelled(envAs), ".schist", "memory", "agent-state.db"));
    expect(await mode(db)).toBe(0o600);
  });

  it("keeps group access on a shared file the default path links to", async () => {
    const shared = path.join(tempDir, "shared", "team.db");
    await seed(shared, 0o660);
    const link = path.join(tempDir, ".schist", "memory", "agent-state.db");
    await fs.mkdir(path.dirname(link), { recursive: true });
    await fs.symlink(shared, link);
    addUnderHome(tempDir);
    expect(await mode(shared)).toBe(0o660);
  });

  it("creates group-usable directories for a shared path under a setgid directory", async () => {
    process.umask(0o002);
    await fs.chmod(tempDir, 0o2775);
    process.env.SCHIST_MEMORY_DB = path.join(tempDir, "newdir", "team.db");
    add();
    expect((await fs.stat(path.join(tempDir, "newdir"))).mode & 0o7777).toBe(0o2770);
    expect(await mode(process.env.SCHIST_MEMORY_DB)).toBe(0o640);
  });

  it("keeps group access on a SCHIST_MEMORY_DB file, and removes access for others", async () => {
    const dbPath = process.env.SCHIST_MEMORY_DB!;
    await fs.chmod(tempDir, 0o2775);
    new Database(dbPath).close();
    for (const [before, after] of [[0o660, 0o660], [0o666, 0o660], [0o644, 0o640]]) {
      await fs.chmod(dbPath, before);
      add();
      expect(await mode(dbPath)).toBe(after);
    }
    expect((await fs.stat(tempDir)).mode & 0o7777).toBe(0o2775);
  });

  it.each([0o444, 0o400])("leaves a read-only DB read-only (%s), refusing every write", async (frozen) => {
    const dbPath = process.env.SCHIST_MEMORY_DB!;
    add();
    await fs.chmod(dbPath, frozen);
    for (let call = 0; call < 3; call++) {
      expect(add).toThrow(/readonly/);
      expect((await mode(dbPath)) & 0o222).toBe(0);
    }
  });

  it("tightens -wal and -shm beside the real file of a symlinked DB", async () => {
    const real = path.join(tempDir, "real.db");
    await fs.symlink(real, process.env.SCHIST_MEMORY_DB!);
    const holder = new Database(real);
    try {
      holder.pragma("journal_mode = WAL");
      holder.exec("CREATE TABLE t (x); INSERT INTO t VALUES (1)");
      const files = ["", "-wal", "-shm"].map((suffix) => real + suffix);
      for (const file of files) await fs.chmod(file, 0o644);
      add();
      for (const file of files) expect(await mode(file)).toBe(0o640);
    } finally {
      holder.close();
    }
  });
});

// ---------------------------------------------------------------------------
// add_memory — owner enforcement
// ---------------------------------------------------------------------------

describe("addMemory", () => {
  it("inserts a memory entry and returns id + created_at", () => {
    process.env.SCHIST_AGENT_ID = "sansan";
    const result = addMemory({
      owner: "sansan",
      entry_type: "decision",
      content: "Use SQLite for memory store",
      confidence: "high",
    });
    expect(result.id).toBeGreaterThan(0);
    expect(typeof result.created_at).toBe("string");
  });

  it("rejects wrong owner when SCHIST_AGENT_ID is set", () => {
    process.env.SCHIST_AGENT_ID = "ninjia";
    expect(() =>
      addMemory({ owner: "sansan", entry_type: "decision", content: "test" })
    ).toThrow();
  });

  it("allows correct owner when SCHIST_AGENT_ID is set", () => {
    process.env.SCHIST_AGENT_ID = "sansan";
    const result = addMemory({
      owner: "sansan",
      entry_type: "lesson",
      content: "Always check admin role in app layer",
    });
    expect(result.id).toBeGreaterThan(0);
  });

  it("rejects invalid entry_type CHECK constraint", () => {
    process.env.SCHIST_AGENT_ID = "sansan";
    expect(() =>
      addMemory({ owner: "sansan", entry_type: "invalid_type", content: "test" })
    ).toThrow();
  });

  it("stores and returns tags as array", () => {
    process.env.SCHIST_AGENT_ID = "sansan";
    addMemory({
      owner: "sansan",
      entry_type: "completion",
      content: "PR #266 merged",
      tags: ["rollup", "kiosk"],
    });
    const results = searchMemory({ owner: "sansan" });
    expect(results[0].tags).toEqual(["rollup", "kiosk"]);
  });

  it("throws CONFIG_ERROR when SCHIST_AGENT_ID is not set", () => {
    delete process.env.SCHIST_AGENT_ID;
    try {
      addMemory({ owner: "sansan", entry_type: "decision", content: "test" });
      fail("Expected error to be thrown");
    } catch (e: unknown) {
      expect(e).toBeInstanceOf(Error);
      expect((e as Error).message).toMatch(/SCHIST_AGENT_ID/);
      expect((e as Record<string, unknown>).error).toBe("CONFIG_ERROR");
    }
  });
});

// ---------------------------------------------------------------------------
// searchMemory
// ---------------------------------------------------------------------------

describe("searchMemory", () => {
  beforeEach(() => {
    addMemoryAs("sansan", { entry_type: "decision", content: "Use SQLite WAL mode", tags: ["infra"] });
    addMemoryAs("ninjia", { entry_type: "lesson", content: "Check RLS policies before merge", tags: ["security"] });
    addMemoryAs("sansan", { entry_type: "blocker", content: "Ninjia CSO review pending", tags: ["rollup"] });
  });

  it("returns all entries with no filter", () => {
    const results = searchMemory({});
    expect(results.length).toBe(3);
  });

  it("filters by owner", () => {
    const results = searchMemory({ owner: "sansan" });
    expect(results.every(r => r.owner === "sansan")).toBe(true);
    expect(results.length).toBe(2);
  });

  it("filters by entry_type", () => {
    const results = searchMemory({ entry_type: "lesson" });
    expect(results.length).toBe(1);
    expect(results[0].content).toContain("RLS");
  });

  it("searches by text query", () => {
    const results = searchMemory({ query: "SQLite" });
    expect(results.length).toBeGreaterThanOrEqual(1);
    expect(results.some(r => r.content.includes("SQLite"))).toBe(true);
  });

  it("returns rows starting from the requested offset (non-FTS path)", () => {
    // Seed 5 entries with deterministic content (in addition to beforeEach's 3)
    for (let i = 0; i < 5; i++) {
      addMemoryAs("sansan", { entry_type: "decision", content: `pad-entry-${i}` });
    }
    const all = searchMemory({ owner: "sansan", limit: 50 });
    expect(all.length).toBeGreaterThanOrEqual(7); // 2 from beforeEach + 5
    const page1 = searchMemory({ owner: "sansan", limit: 3, offset: 0 });
    const page2 = searchMemory({ owner: "sansan", limit: 3, offset: 3 });
    expect(page1.length).toBe(3);
    expect(page2.length).toBeGreaterThanOrEqual(1);
    // Pages disjoint by id
    const ids1 = new Set(page1.map(r => r.id));
    for (const r of page2) {
      expect(ids1.has(r.id)).toBe(false);
    }
  });

  it("returns rows starting from the requested offset (FTS path)", () => {
    addMemoryAs("sansan", { entry_type: "decision", content: "tiebreaker fixture alpha" });
    addMemoryAs("sansan", { entry_type: "decision", content: "tiebreaker fixture beta" });
    addMemoryAs("sansan", { entry_type: "decision", content: "tiebreaker fixture gamma" });
    const page1 = searchMemory({ query: "tiebreaker fixture", limit: 2, offset: 0 });
    const page2 = searchMemory({ query: "tiebreaker fixture", limit: 2, offset: 2 });
    expect(page1.length).toBe(2);
    expect(page2.length).toBeGreaterThanOrEqual(1);
    const ids1 = new Set(page1.map(r => r.id));
    for (const r of page2) {
      expect(ids1.has(r.id)).toBe(false);
    }
  });

  it("non-FTS path orders by created_at DESC then id ASC (tiebreaker is deterministic)", () => {
    // Force a created_at tie by inserting via raw SQL with an explicit timestamp.
    // addMemoryAs uses datetime('now') (1-second granularity), which on a slow
    // runner could roll across the second-boundary and skip exercising the
    // id-ASC tiebreaker. Direct insert with a fixed created_at pins the test.
    const db = new Database(process.env.SCHIST_MEMORY_DB!);
    try {
      const stmt = db.prepare(`
        INSERT INTO agent_memory (owner, date, entry_type, content, tags, confidence, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
      `);
      const fixed = "2026-05-15 12:00:00";
      stmt.run("sansan", "2026-05-15", "decision", "same-content-tiebreaker", null, "medium", fixed);
      stmt.run("sansan", "2026-05-15", "decision", "same-content-tiebreaker", null, "medium", fixed);
    } finally {
      db.close();
    }
    const both = searchMemory({ owner: "sansan", entry_type: "decision" });
    const sameContentRows = both.filter(r => r.content === "same-content-tiebreaker");
    expect(sameContentRows.length).toBe(2);
    // Both rows share the same fixed created_at — id ASC tiebreaker must apply.
    expect(sameContentRows[0].created_at).toBe(sameContentRows[1].created_at);
    expect(sameContentRows[0].id).toBeLessThan(sameContentRows[1].id);
  });

  it("FTS path orders by bm25 then id ASC (tiebreaker is deterministic)", () => {
    // Two entries with identical bm25 rank against a generic query — id ASC
    // breaks ties.
    addMemoryAs("sansan", { entry_type: "decision", content: "identical relevance fixture" });
    addMemoryAs("sansan", { entry_type: "decision", content: "identical relevance fixture" });
    const rows = searchMemory({ query: "identical relevance fixture" });
    const matches = rows.filter(r => r.content === "identical relevance fixture");
    expect(matches.length).toBe(2);
    expect(matches[0].id).toBeLessThan(matches[1].id);
  });

  it("SQL layer: limit: 0 returns zero rows (tool layer is responsible for 0 → default collapse)", () => {
    // Documents the locked contract: searchMemory passes limit through to SQL,
    // does NOT collapse 0 → 50. The tool layer (tools.ts) handles the collapse
    // so the queryHash semantics match (per spec canonicalize rule that
    // limit:0 ↔ limit:undefined in the hash).
    addMemoryAs("sansan", { entry_type: "decision", content: "pass-through-fixture" });
    const rows = searchMemory({ owner: "sansan", limit: 0 });
    expect(rows).toEqual([]);
  });

  it("SQL layer: negative offset is tolerated by SQLite (no throw)", () => {
    // Documents the locked contract: searchMemory does NOT validate offset.
    // The tool layer is responsible for normalising. Verifies SQLite's
    // tolerance of negative OFFSET (treated as 0, no error).
    addMemoryAs("sansan", { entry_type: "decision", content: "neg-offset-fixture" });
    expect(() => searchMemory({ owner: "sansan", offset: -1 })).not.toThrow();
  });
});

// ---------------------------------------------------------------------------
// set_agent_state — key prefix enforcement
// ---------------------------------------------------------------------------

describe("setAgentState", () => {
  it("allows owner to set their own prefixed key", () => {
    process.env.SCHIST_AGENT_ID = "sansan";
    const result = setAgentState("sansan.current_pr", 266, "sansan");
    expect(result.key).toBe("sansan.current_pr");
  });

  it("rejects key with wrong prefix", () => {
    process.env.SCHIST_AGENT_ID = "sansan";
    expect(() => setAgentState("ninjia.current_task", "review", "sansan")).toThrow();
  });

  it("allows team.* for configured team owner", () => {
    process.env.SCHIST_AGENT_ID = "orchestrator";
    process.env.SCHIST_TEAM_OWNER = "orchestrator";
    const result = setAgentState("team.active_blockers", ["PR #266"], "orchestrator");
    expect(result.key).toBe("team.active_blockers");
  });

  it("rejects team.* when no team owner is configured", () => {
    process.env.SCHIST_AGENT_ID = "orchestrator";
    expect(() => setAgentState("team.active_blockers", [], "orchestrator"))
      .toThrow(/SCHIST_TEAM_OWNER/);
  });

  it("rejects team.* for non-team owner", () => {
    process.env.SCHIST_AGENT_ID = "sansan";
    process.env.SCHIST_TEAM_OWNER = "orchestrator";
    expect(() => setAgentState("team.active_blockers", [], "sansan")).toThrow();
  });

  it("stores and retrieves JSON value", () => {
    process.env.SCHIST_AGENT_ID = "sansan";
    setAgentState("sansan.meta", { pr: 266, status: "open" }, "sansan");
    const entry = getAgentState("sansan.meta");
    expect(entry).not.toBeNull();
    expect(entry!.value).toEqual({ pr: 266, status: "open" });
  });

  it("returns null for missing key", () => {
    const entry = getAgentState("sansan.nonexistent");
    expect(entry).toBeNull();
  });

  it("throws OWNERSHIP_ERROR when agent B tries to overwrite agent A's key", () => {
    // Agent A sets the key
    setStateAs("ninjia", "ninjia.secret_key", "original_value");

    // Agent B (with matching prefix via team scenario isn't possible, so we
    // test via direct DB setup): insert a key with owner=ninjia, then agent
    // sansan tries to overwrite with a key that has ninjia prefix.
    // Since prefix check fires first for sansan->ninjia prefix, we need a
    // scenario where prefix passes but owner differs.
    // Use team.* key: orchestrator sets it, then another orchestrator-impersonating agent
    // can't hijack. Actually the simplest: ninjia sets ninjia.x, then
    // another caller claiming to be ninjia but actually being someone else
    // via raw DB manipulation. But with assertOwner, the env var must match.
    //
    // Real scenario: Agent A (ninjia) creates ninjia.task, then the DB has
    // owner=ninjia. Now if SCHIST_AGENT_ID changes to a different value but
    // someone calls setAgentState with owner matching the new SCHIST_AGENT_ID
    // and a key that already exists with a different owner.
    //
    // Simplest: use team.* keys — orchestrator creates team.x, then we change
    // owner in DB to simulate another agent, and orchestrator tries to overwrite.
    // Actually even simpler: directly test the ownership check.

    // orchestrator sets team.shared
    process.env.SCHIST_TEAM_OWNER = "orchestrator";
    setStateAs("orchestrator", "team.shared", "orchestrator_data");

    // Manually change the owner in DB to simulate a different agent owning it
    const db = new Database(process.env.SCHIST_MEMORY_DB!);
    db.prepare("UPDATE agent_state SET owner = 'ninjia' WHERE key = 'team.shared'").run();
    db.close();

    // Now orchestrator tries to overwrite — should fail with OWNERSHIP_ERROR
    process.env.SCHIST_AGENT_ID = "orchestrator";
    try {
      setAgentState("team.shared", "hijack", "orchestrator");
      fail("Expected error to be thrown");
    } catch (e: unknown) {
      expect(e).toBeInstanceOf(Error);
      expect((e as Error).message).toMatch(/owned by another agent/);
      expect((e as Record<string, unknown>).error).toBe("OWNERSHIP_ERROR");
    }
  });

  it("does not overwrite a row inserted between ownership check and upsert", () => {
    getAgentState("team.shared"); // initialize schema
    const db = new Database(process.env.SCHIST_MEMORY_DB!);
    db.exec(`
      CREATE TRIGGER simulate_concurrent_owner
      BEFORE INSERT ON agent_state
      WHEN NEW.key = 'team.shared' AND NEW.owner = 'orchestrator'
      BEGIN
        INSERT INTO agent_state (key, value, owner)
        VALUES (NEW.key, '"ninjia_data"', 'ninjia');
      END;
    `);
    db.close();

    process.env.SCHIST_TEAM_OWNER = "orchestrator";
    process.env.SCHIST_AGENT_ID = "orchestrator";
    expect(() => setAgentState("team.shared", "hijack", "orchestrator"))
      .toThrow(/owned by another agent/);

    const entry = getAgentState("team.shared");
    expect(entry).not.toBeNull();
    expect(entry!.owner).toBe("ninjia");
    expect(entry!.value).toBe("ninjia_data");
  });
});

// ---------------------------------------------------------------------------
// get_agent_state — tool handler into formatToolResult (#678)
// ---------------------------------------------------------------------------

describe("get_agent_state through the tool layer (#678)", () => {
  // formatToolResult wraps the handler's result in {state}. Feeding it a
  // hand-built entry only tests the formatter; if the HANDLER ever started
  // returning {state: ...} itself the two would double-wrap, so run the real
  // handler into the real formatter and validate what a client would receive.
  const validate = (structured: unknown) => {
    const check = new Ajv().compile(OUTPUT_SCHEMAS.get_agent_state);
    return { ok: check(structured), errors: check.errors };
  };

  it("a stored state is wrapped exactly once and satisfies the schema", async () => {
    setStateAs("sansan", "sansan.tool_layer", { step: 3 });
    const result = await get_agent_state(tempDir, { key: "sansan.tool_layer" });
    const response = formatToolResult("get_agent_state", result);
    const structured = "structuredContent" in response ? response.structuredContent : undefined;

    expect((structured as { state: { key?: string } }).state.key).toBe("sansan.tool_layer");
    expect((structured as { state: { value?: unknown } }).state.value).toEqual({ step: 3 });
    expect(validate(structured)).toEqual({ ok: true, errors: null });
  });

  it("a missing key is {state: null} and satisfies the schema", async () => {
    const result = await get_agent_state(tempDir, { key: "sansan.absent" });
    const response = formatToolResult("get_agent_state", result);
    const structured = "structuredContent" in response ? response.structuredContent : undefined;

    expect(structured).toEqual({ state: null });
    expect(validate(structured)).toEqual({ ok: true, errors: null });
  });
});

describe("an expired agent_state row", () => {
  function expire(key: string) {
    const db = new Database(process.env.SCHIST_MEMORY_DB!);
    db.prepare("UPDATE agent_state SET updated_at = datetime('now', '-2 hours') WHERE key = ?").run(key);
    db.close();
  }

  it("does not stop a new SCHIST_TEAM_OWNER from setting the key", () => {
    process.env.SCHIST_TEAM_OWNER = "old-lead";
    setStateAs("old-lead", "team.focus", "a", 1);
    expire("team.focus");
    process.env.SCHIST_TEAM_OWNER = "new-lead";
    setStateAs("new-lead", "team.focus", "b");
    expect(getAgentState("team.focus")).toMatchObject({ owner: "new-lead", value: "b" });
  });

  it("still blocks a new SCHIST_TEAM_OWNER while unexpired", () => {
    process.env.SCHIST_TEAM_OWNER = "old-lead";
    setStateAs("old-lead", "team.focus", "a", 1);
    process.env.SCHIST_TEAM_OWNER = "new-lead";
    expect(() => setStateAs("new-lead", "team.focus", "b")).toThrow(/owned by another agent/);
  });

  it("is reported as not deleted", () => {
    setStateAs("sansan", "sansan.temp", "x", 1);
    expire("sansan.temp");
    // The file's afterEach clears it.
    process.env.SCHIST_AGENT_ID = "sansan";
    expect(deleteAgentState("sansan.temp", "sansan")).toEqual({ deleted: false });
  });
});

// ---------------------------------------------------------------------------
// deleteAgentState — owner enforcement
// ---------------------------------------------------------------------------

describe("deleteAgentState", () => {
  it("deletes own key and returns deleted=true", () => {
    setStateAs("sansan", "sansan.temp", "value");
    process.env.SCHIST_AGENT_ID = "sansan";
    const result = deleteAgentState("sansan.temp", "sansan");
    expect(result.deleted).toBe(true);
    expect(getAgentState("sansan.temp")).toBeNull();
  });

  it("returns deleted=false for non-existent key", () => {
    process.env.SCHIST_AGENT_ID = "sansan";
    const result = deleteAgentState("sansan.missing", "sansan");
    expect(result.deleted).toBe(false);
  });

  it("rejects deleting another agent's key", () => {
    setStateAs("ninjia", "ninjia.secret", "val");
    // sansan trying to delete ninjia's key — prefix check fires first
    process.env.SCHIST_AGENT_ID = "sansan";
    expect(() => deleteAgentState("ninjia.secret", "sansan")).toThrow();
  });
});

// ---------------------------------------------------------------------------
// searchMemory — FTS5 query sanitization (C2 fix)
// ---------------------------------------------------------------------------

describe("searchMemory — FTS5 sanitization", () => {
  beforeEach(() => {
    addMemoryAs("sansan", { entry_type: "decision", content: "Set up research-db schema", tags: ["infra"] });
  });

  it("handles hyphenated query without throwing", () => {
    // Before the fix, 'research-db' was interpreted as FTS5 column subtraction
    const results = searchMemory({ query: "research-db" });
    expect(Array.isArray(results)).toBe(true);
  });
});

// ---------------------------------------------------------------------------
// addConceptAlias — writable DB handle (C1 fix)
// ---------------------------------------------------------------------------

describe("addConceptAlias", () => {
  let vaultDir: string;

  beforeEach(async () => {
    vaultDir = await fs.mkdtemp(path.join(os.tmpdir(), "schist-alias-test-"));
    const schistDir = path.join(vaultDir, ".schist");
    await fs.mkdir(schistDir, { recursive: true });
    // Create a minimal schist.db with concept_aliases table.
    const db = new Database(path.join(schistDir, "schist.db"));
    db.exec(`
      CREATE TABLE concepts (
        slug TEXT PRIMARY KEY,
        name TEXT NOT NULL
      );

      INSERT INTO concepts (slug, name) VALUES
        ('ml', 'ML'),
        ('machine-learning', 'Machine Learning'),
        ('statistical-learning', 'Statistical Learning'),
        ('ai', 'AI');

      CREATE TABLE IF NOT EXISTS concept_aliases (
        duplicate_slug  TEXT NOT NULL REFERENCES concepts(slug),
        canonical_slug  TEXT NOT NULL REFERENCES concepts(slug),
        reason          TEXT,
        created_by      TEXT NOT NULL,
        created_at      TEXT NOT NULL DEFAULT (datetime('now')),
        PRIMARY KEY (duplicate_slug, canonical_slug)
      );
    `);
    db.close();
  });

  afterEach(async () => {
    await fs.rm(vaultDir, { recursive: true, force: true });
  });

  it("creates an alias and returns it", () => {
    process.env.SCHIST_AGENT_ID = "sansan";
    const alias = addConceptAlias(vaultDir, "ml", "machine-learning", "abbreviation", "sansan");
    expect(alias.duplicate_slug).toBe("ml");
    expect(alias.canonical_slug).toBe("machine-learning");
    expect(alias.reason).toBe("abbreviation");
    expect(alias.created_by).toBe("sansan");
    expect(typeof alias.created_at).toBe("string");
  });

  it("omits reason when none was supplied, so the result satisfies the output schema (#680)", () => {
    // reason is optional and stored as SQL NULL; better-sqlite3 hands NULL back
    // as JS null, which `{ type: "string" }` rejects. A client that validates
    // structuredContent against the advertised outputSchema would fail every
    // call that left reason out.
    process.env.SCHIST_AGENT_ID = "sansan";
    const alias = addConceptAlias(vaultDir, "ml", "machine-learning", undefined, "sansan");
    expect("reason" in alias).toBe(false);

    const response = formatToolResult("add_concept_alias", alias);
    const validate = new Ajv().compile(OUTPUT_SCHEMAS.add_concept_alias);
    const ok = validate("structuredContent" in response ? response.structuredContent : undefined);
    expect({ ok, errors: validate.errors }).toEqual({ ok: true, errors: null });
  });

  it("throws when SCHIST_AGENT_ID is not set", () => {
    delete process.env.SCHIST_AGENT_ID;
    expect(() =>
      addConceptAlias(vaultDir, "dl", "deep-learning", undefined, "sansan")
    ).toThrow(/SCHIST_AGENT_ID/);
  });

  it("throws when SCHIST_AGENT_ID mismatches created_by", () => {
    process.env.SCHIST_AGENT_ID = "ninjia";
    expect(() =>
      addConceptAlias(vaultDir, "ml", "machine-learning", "test", "sansan")
    ).toThrow();
  });

  it("throws NOT_FOUND when either concept slug does not exist", () => {
    // Pre-#481 this surfaced as a bare FK failure; now it names the missing
    // slug and what to do about it.
    process.env.SCHIST_AGENT_ID = "sansan";
    expect(() =>
      addConceptAlias(vaultDir, "dl", "machine-learning", "test", "sansan")
    ).toThrow(/not in the index: dl/);
    expect(() =>
      addConceptAlias(vaultDir, "ml", "deep-learning", "test", "sansan")
    ).toThrow(/not in the index: deep-learning/);
    try {
      addConceptAlias(vaultDir, "dl", "machine-learning", "test", "sansan");
    } catch (e) {
      expect((e as { error?: string }).error).toBe("NOT_FOUND");
    }
  });

  it("rejects a self-referential alias (#490)", () => {
    process.env.SCHIST_AGENT_ID = "sansan";
    expect(() =>
      addConceptAlias(vaultDir, "ml", "ml", "test", "sansan")
    ).toThrow(/must be different/);
  });

  it("rejects aliasing to a slug that is itself a duplicate (#495 chain guard)", () => {
    process.env.SCHIST_AGENT_ID = "sansan";
    addConceptAlias(vaultDir, "ml", "machine-learning", undefined, "sansan");
    expect(() =>
      addConceptAlias(vaultDir, "ai", "ml", undefined, "sansan")
    ).toThrow(/alias 'ai' to 'machine-learning' instead/);
  });

  it("re-aliasing repoints to the new canonical instead of accumulating", () => {
    process.env.SCHIST_AGENT_ID = "sansan";
    addConceptAlias(vaultDir, "ml", "machine-learning", undefined, "sansan");
    const second = addConceptAlias(vaultDir, "ml", "statistical-learning", undefined, "sansan");
    expect(second.replaced_canonical).toBe("machine-learning");

    const db = new Database(path.join(vaultDir, ".schist", "schist.db"));
    const rows = db.prepare("SELECT duplicate_slug, canonical_slug FROM concept_aliases").all();
    db.close();
    expect(rows).toEqual([
      { duplicate_slug: "ml", canonical_slug: "statistical-learning" },
    ]);
  });

  it("demoting a canonical repoints its existing duplicates (flat forest)", () => {
    process.env.SCHIST_AGENT_ID = "sansan";
    addConceptAlias(vaultDir, "ml", "machine-learning", undefined, "sansan");
    const result = addConceptAlias(
      vaultDir, "machine-learning", "statistical-learning", undefined, "sansan");
    expect(result.repointed).toEqual(["ml"]);

    const db = new Database(path.join(vaultDir, ".schist", "schist.db"));
    const rows = db
      .prepare("SELECT duplicate_slug, canonical_slug FROM concept_aliases ORDER BY duplicate_slug")
      .all();
    db.close();
    // Depth stays 1: both ml and machine-learning point straight at the root.
    expect(rows).toEqual([
      { duplicate_slug: "machine-learning", canonical_slug: "statistical-learning" },
      { duplicate_slug: "ml", canonical_slug: "statistical-learning" },
    ]);
  });

  it("sweeps a legacy self-row on the target canonical instead of rejecting", () => {
    // Pre-#489 servers could store canon→canon. The chain guard must not
    // read that row as "canon is a duplicate of canon" and tell the caller
    // to repeat the exact call it just rejected (adversarial-review P1).
    process.env.SCHIST_AGENT_ID = "sansan";
    const db0 = new Database(path.join(vaultDir, ".schist", "schist.db"));
    db0.prepare(
      "INSERT INTO concept_aliases (duplicate_slug, canonical_slug, created_by) VALUES (?, ?, ?)"
    ).run("machine-learning", "machine-learning", "legacy");
    db0.close();

    const alias = addConceptAlias(vaultDir, "ml", "machine-learning", undefined, "sansan");
    expect(alias.canonical_slug).toBe("machine-learning");

    const db = new Database(path.join(vaultDir, ".schist", "schist.db"));
    const rows = db.prepare("SELECT duplicate_slug, canonical_slug FROM concept_aliases").all();
    db.close();
    expect(rows).toEqual([
      { duplicate_slug: "ml", canonical_slug: "machine-learning" },
    ]);
  });

  it("reversing an alias flips canonical direction without leaving a chain", () => {
    process.env.SCHIST_AGENT_ID = "sansan";
    addConceptAlias(vaultDir, "ml", "machine-learning", undefined, "sansan");
    addConceptAlias(vaultDir, "machine-learning", "ml", undefined, "sansan");

    const db = new Database(path.join(vaultDir, ".schist", "schist.db"));
    const rows = db.prepare("SELECT duplicate_slug, canonical_slug FROM concept_aliases").all();
    db.close();
    expect(rows).toEqual([
      { duplicate_slug: "machine-learning", canonical_slug: "ml" },
    ]);
  });
});
