// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { afterAll, afterEach, beforeEach, describe, expect, jest, test } from "@jest/globals";
import Ajv from "ajv";
import Database from "better-sqlite3";
import * as fs from "fs/promises";
import * as os from "os";
import * as path from "path";
import { execFile as execFileCb } from "child_process";
import { promisify } from "util";
import {
  add_memory, compose_brief, delete_agent_state, get_context, list_concepts, query_graph,
  resetSpokePushTrackerForTesting, search_memory, set_agent_state, sync_retry, sync_status,
} from "../src/tools.js";
import { formatToolResult, OUTPUT_SCHEMAS } from "../src/output-contract.js";
import { resetCursorForTesting } from "../src/protocol/index.js";

// The advertised outputSchema is a contract with clients. For each read and
// state tool below the real handler runs against a small fixture, its result
// goes through formatToolResult, and the structured content is validated
// against OUTPUT_SCHEMAS. The schemas allow extra properties, so only a
// missing or mistyped declared field fails; each test also checks that the
// fixture produced the fields it means to cover, so a passing validation is
// not an empty one.

// Each test builds a git vault (about five git processes); the cluster runs
// suites under load, so do not rely on jest's default 5 s.
jest.setTimeout(30_000);

const execFile = promisify(execFileCb);
const createdDirs = new Set<string>();
const ajv = new Ajv();

function validated(tool: string, result: unknown): Record<string, unknown> {
  const response = formatToolResult(tool, result);
  expect("isError" in response ? response.content[0].text : "").toBe("");
  const wire = JSON.parse(JSON.stringify((response as { structuredContent?: unknown }).structuredContent));
  const validate = ajv.compile(OUTPUT_SCHEMAS[tool]);
  expect({ tool, ok: validate(wire), errors: validate.errors }).toEqual({ tool, ok: true, errors: null });
  return wire as Record<string, unknown>;
}

async function git(dir: string, ...args: string[]): Promise<void> {
  await execFile("git", args, { cwd: dir });
}

/** A git vault with an index holding docs, concepts, edges and full-text rows. */
async function makeVault(opts: { spoke?: boolean } = {}): Promise<string> {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), "schist-read-contract-"));
  createdDirs.add(dir);
  await git(dir, "init");
  await git(dir, "config", "user.email", "test@test.com");
  await git(dir, "config", "user.name", "Test");
  await fs.writeFile(path.join(dir, ".gitignore"), ".schist/\n");
  await fs.mkdir(path.join(dir, "notes"), { recursive: true });
  await fs.writeFile(path.join(dir, "notes", "alpha.md"), "---\ntitle: Alpha\n---\nalpha body\n");
  await git(dir, "add", ".");
  await git(dir, "commit", "-m", "init");
  await fs.mkdir(path.join(dir, ".schist"), { recursive: true });
  if (opts.spoke) {
    await fs.writeFile(path.join(dir, ".schist", "spoke.yaml"), "hub: file:///nonexistent\nidentity: test\nscope: notes\n");
  }
  const db = new Database(path.join(dir, ".schist", "schist.db"));
  db.exec(`
    CREATE TABLE docs (
      id TEXT PRIMARY KEY, title TEXT NOT NULL, date TEXT,
      status TEXT DEFAULT 'draft', tags TEXT, concepts TEXT,
      body TEXT NOT NULL DEFAULT '', scope TEXT DEFAULT 'global',
      source TEXT, confidence TEXT,
      created_at TEXT DEFAULT (datetime('now')), updated_at TEXT DEFAULT (datetime('now'))
    );
    CREATE TABLE concepts (
      slug TEXT PRIMARY KEY, title TEXT NOT NULL, description TEXT, tags TEXT,
      created_at TEXT DEFAULT (datetime('now'))
    );
    CREATE TABLE edges (
      id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, target TEXT NOT NULL,
      type TEXT NOT NULL, context TEXT, created_at TEXT DEFAULT (datetime('now')),
      UNIQUE(source, target, type)
    );
    CREATE VIRTUAL TABLE docs_fts USING fts5(
      title, body, tags, scope UNINDEXED, content='docs', content_rowid='rowid'
    );
    CREATE TRIGGER docs_ai AFTER INSERT ON docs BEGIN
      INSERT INTO docs_fts(rowid, title, body, tags, scope)
      VALUES (new.rowid, new.title, new.body, new.tags, new.scope);
    END;
  `);
  const insertDoc = db.prepare(
    "INSERT INTO docs (id, title, date, tags, concepts, body) VALUES (?, ?, ?, ?, ?, ?)",
  );
  insertDoc.run("notes/alpha.md", "Alpha", "2026-01-01", JSON.stringify(["red", "blue"]), JSON.stringify(["c-one"]), "alpha body about catalogs");
  insertDoc.run("notes/beta.md", "Beta", "2026-01-02", JSON.stringify(["red"]), JSON.stringify(["c-one", "c-two"]), "beta body about catalogs");
  db.prepare("INSERT INTO concepts (slug, title, description, tags) VALUES (?, ?, ?, ?)")
    .run("c-one", "C One", "first concept", JSON.stringify(["t"]));
  db.prepare("INSERT INTO concepts (slug, title, description, tags) VALUES (?, ?, ?, ?)")
    .run("c-two", "C Two", "second concept", JSON.stringify([]));
  db.prepare("INSERT INTO edges (source, target, type) VALUES (?, ?, ?)").run("notes/alpha.md", "notes/beta.md", "extends");
  db.prepare("INSERT INTO edges (source, target, type) VALUES (?, ?, ?)").run("notes/alpha.md", "c-one", "related");
  db.close();
  return dir;
}

const envKeys = ["SCHIST_BIN", "SCHIST_AGENT_ID", "SCHIST_AGENT_NAME", "SCHIST_ALLOWED_AGENTS", "SCHIST_MEMORY_DB", "SCHIST_VAULT_PATH"] as const;
const envSnapshot: Record<string, string | undefined> = {};
let memDir: string;

beforeEach(async () => {
  for (const k of envKeys) {
    envSnapshot[k] = process.env[k];
    delete process.env[k];
  }
  memDir = await fs.mkdtemp(path.join(os.tmpdir(), "schist-read-contract-mem-"));
  createdDirs.add(memDir);
  process.env.SCHIST_MEMORY_DB = path.join(memDir, "agent-state.db");
  process.env.SCHIST_AGENT_ID = "contract-agent";
  resetCursorForTesting();
  resetSpokePushTrackerForTesting();
});

afterEach(() => {
  for (const k of envKeys) {
    if (envSnapshot[k] === undefined) delete process.env[k];
    else process.env[k] = envSnapshot[k];
  }
});

afterAll(async () => {
  for (const dir of createdDirs) await fs.rm(dir, { recursive: true, force: true });
});

describe("handler output validates against OUTPUT_SCHEMAS: memory and agent state (#690)", () => {
  test("add_memory", async () => {
    const vault = await makeVault();
    const wire = validated("add_memory", await add_memory(vault, {
      owner: "contract-agent", entry_type: "decision", content: "pick the schema",
    }));
    expect(wire).toMatchObject({ id: expect.any(Number), created_at: expect.any(String), db: expect.any(String) });
  });

  test("search_memory", async () => {
    const vault = await makeVault();
    await add_memory(vault, { owner: "contract-agent", entry_type: "decision", content: "pick the schema", tags: ["a"], related_doc: "notes/alpha.md" });
    const wire = validated("search_memory", await search_memory(vault, { owner: "contract-agent" }));
    const entries = wire.entries as Array<Record<string, unknown>>;
    expect(entries).toHaveLength(1);
    expect(entries[0]).toMatchObject({ owner: "contract-agent", entry_type: "decision", related_doc: "notes/alpha.md" });
  });

  test("set_agent_state", async () => {
    const vault = await makeVault();
    const wire = validated("set_agent_state", await set_agent_state(vault, {
      key: "contract-agent.session", value: { step: 1 }, owner: "contract-agent",
    }));
    expect(wire).toMatchObject({ key: "contract-agent.session", updated_at: expect.any(String) });
  });

  test("delete_agent_state, for a key that existed and one that did not", async () => {
    const vault = await makeVault();
    await set_agent_state(vault, { key: "contract-agent.session", value: 1, owner: "contract-agent" });
    expect(validated("delete_agent_state", await delete_agent_state(vault, { key: "contract-agent.session", owner: "contract-agent" })))
      .toEqual({ deleted: true });
    expect(validated("delete_agent_state", await delete_agent_state(vault, { key: "contract-agent.session", owner: "contract-agent" })))
      .toEqual({ deleted: false });
  });
});

describe("handler output validates against OUTPUT_SCHEMAS: index readers (#690)", () => {
  test("get_context at every depth, with the recentMemory block present", async () => {
    const vault = await makeVault();
    await add_memory(vault, { owner: "contract-agent", entry_type: "lesson", content: "remember this", related_doc: "notes/alpha.md" });
    const counts = { noteCount: 2, conceptCount: 2, edgeCount: 2 };

    // minimal: counts only.
    const minimal = validated("get_context", await get_context(vault, { depth: "minimal" }));
    expect(minimal).toEqual(counts);

    // standard: the vault block, recent notes, hot concepts and recent memory.
    const standard = validated("get_context", await get_context(vault, { depth: "standard" }));
    expect(standard.vault).toMatchObject({ path: vault, ...counts });
    expect((standard.recent as unknown[]).length).toBe(2);
    expect((standard.hotConcepts as unknown[]).length).toBe(2);
    expect(standard.recentMemory).toMatchObject({ owner: "contract-agent", entries: [expect.objectContaining({ content: "remember this" })] });
    expect(standard.tagCloud).toBeUndefined();

    // full needs a verbose reason; without one it is downgraded and says so.
    const downgraded = validated("get_context", await get_context(vault, { depth: "full" }));
    expect(downgraded.verboseNote).toEqual(expect.stringContaining("downgraded"));

    const full = validated("get_context", await get_context(vault, { depth: "full", verbose: "checking the output contract" }));
    expect(full.vault).toMatchObject({ path: vault, ...counts });
    expect(full.tagCloud).toEqual([{ tag: "red", count: 2 }, { tag: "blue", count: 1 }]);
  });

  test("get_context carries a pending sync failure as syncWarning", async () => {
    const vault = await makeVault();
    await fs.writeFile(path.join(vault, ".schist", "last-sync-error"), "2026-06-02T12:00:00.000Z push exited with code 1\n");
    const wire = validated("get_context", await get_context(vault, { depth: "standard" }));
    expect(typeof wire.syncWarning).toBe("string");
  });

  test("list_concepts", async () => {
    const vault = await makeVault();
    const wire = validated("list_concepts", await list_concepts(vault, {}));
    expect((wire.concepts as Array<Record<string, unknown>>).map((c) => c.slug)).toEqual(["c-one", "c-two"]);
    expect((wire.concepts as Array<Record<string, unknown>>)[0]).toMatchObject({ title: "C One", edgeCount: 1, tags: ["t"] });
  });

  test("list_concepts with a cursor on a capped page", async () => {
    const vault = await makeVault();
    const wire = validated("list_concepts", await list_concepts(vault, { limit: 1 }));
    expect(wire.concepts).toHaveLength(1);
    expect(typeof wire.cursor).toBe("string");
  });

  test("query_graph", async () => {
    const vault = await makeVault();
    const wire = validated("query_graph", await query_graph(vault, { sql: "SELECT id, title FROM docs ORDER BY id" }));
    expect(wire).toMatchObject({ columns: ["id", "title"], rowCount: 2, rows: [["notes/alpha.md", "Alpha"], ["notes/beta.md", "Beta"]] });
  });

  test("compose_brief", async () => {
    const vault = await makeVault();
    const wire = validated("compose_brief", await compose_brief(vault, {
      topic: "catalogs", related_notes: ["notes/beta.md"], related_external: ["github:schist#1"],
    }));
    expect((wire.related_notes as unknown[]).length).toBeGreaterThan(0);
    expect(wire.cross_refs).toEqual(expect.arrayContaining(["github:schist#1"]));
    expect(wire.markdown).toEqual(expect.stringContaining("## Related vault notes"));
    expect(Array.isArray(wire.recent_paths)).toBe(true);
  });
});

describe("handler output validates against OUTPUT_SCHEMAS: sync tools (#690)", () => {
  test("sync_status on a spoke vault", async () => {
    const vault = await makeVault({ spoke: true });
    const wire = validated("sync_status", await sync_status(vault));
    expect(wire).toMatchObject({
      is_spoke: true, hub_head: null, last_sync_error: null,
      clean_working_tree: true, blocked_by_ignored: false, blocking_ignored_paths: [],
    });
    expect(typeof wire.spoke_head).toBe("string");
  });

  test("sync_status with a recorded sync error", async () => {
    const vault = await makeVault({ spoke: true });
    await fs.writeFile(path.join(vault, ".schist", "last-sync-error"), "2026-06-02T12:00:00.000Z push exited with code 1\n");
    const wire = validated("sync_status", await sync_status(vault));
    expect(wire.last_sync_error).toMatchObject({ contents: "push exited with code 1" });
  });

  test("sync_retry, for a successful and a failed push", async () => {
    const vault = await makeVault({ spoke: true });
    const stubDir = await fs.mkdtemp(path.join(os.tmpdir(), "stub-schist-"));
    createdDirs.add(stubDir);
    const stub = path.join(stubDir, "schist");
    const origPath = process.env.PATH;
    process.env.PATH = `${stubDir}:${origPath}`;
    try {
      await fs.writeFile(stub, "#!/bin/sh\nexit 0\n", { mode: 0o755 });
      const ok = validated("sync_retry", await sync_retry(vault, { owner: "contract-agent", mode: "push-only" }));
      expect(ok).toMatchObject({ ok: true, mode: "push-only", phase: "push", retriable: false });
      // Optional in the schema, but always present on success; a rename would otherwise validate.
      expect(typeof ok.cleared_last_sync_error).toBe("boolean");

      await fs.writeFile(stub, "#!/bin/sh\necho 'fatal: unable to access hub' >&2\nexit 1\n", { mode: 0o755 });
      const failed = validated("sync_retry", await sync_retry(vault, { owner: "contract-agent", mode: "push-only" }));
      expect(failed).toMatchObject({ ok: false, phase: "push" });
      expect(typeof failed.message).toBe("string");
    } finally {
      process.env.PATH = origPath;
    }
  }, 60_000);
});
