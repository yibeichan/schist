// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

// #940: create_note and update_note refuse concept slugs that do not exist,
// instead of committing a note whose next ingest mints a stub concept node.
import { afterAll, beforeAll, beforeEach, describe, expect, it, jest } from "@jest/globals";
import * as fs from "fs/promises";
import * as os from "os";
import * as path from "path";
import { execFile as execFileCb } from "child_process";
import { promisify } from "util";
import Database from "better-sqlite3";
import { create_note, update_note, loadVaultConfig } from "../src/tools.js";
import { parseNote } from "../src/markdown-parser.js";
import { tryKnownConceptSlugs } from "../src/sqlite-reader.js";

const execFile = promisify(execFileCb);
const TEST_AGENT = "test-agent";
const created: string[] = [];

beforeAll(() => {
  process.env.SCHIST_AGENT_ID = TEST_AGENT;
});
afterAll(async () => {
  delete process.env.SCHIST_AGENT_ID;
  for (const dir of created) await fs.rm(dir, { recursive: true, force: true });
});

type Config = Awaited<ReturnType<typeof loadVaultConfig>>;

async function makeVault(conceptDir = "concepts"): Promise<{ vault: string; config: Config }> {
  const vault = await fs.mkdtemp(path.join(os.tmpdir(), "schist-concept-exists-"));
  created.push(vault);
  await execFile("git", ["init"], { cwd: vault });
  await execFile("git", ["config", "user.email", "test@test.com"], { cwd: vault });
  await execFile("git", ["config", "user.name", "Test"], { cwd: vault });
  await fs.writeFile(
    path.join(vault, "schist.yaml"),
    `name: Test Vault\nwrite_branch: drafts\ndirectories:\n  - notes\n  - ${conceptDir}\nstatuses:\n  - draft\n  - final\nconnection_types:\n  - extends\n`,
  );
  await execFile("git", ["add", "schist.yaml"], { cwd: vault });
  await execFile("git", ["commit", "-m", "init"], { cwd: vault });
  return { vault, config: await loadVaultConfig(vault) };
}

// A minimal index: only the concepts table (and the alias side table) the
// existence check reads. `withTable: false` builds a database without it.
async function seedIndex(vault: string, slugs: string[], withTable = true): Promise<void> {
  await fs.mkdir(path.join(vault, ".schist"), { recursive: true });
  const db = new Database(path.join(vault, ".schist", "schist.db"));
  try {
    db.exec("CREATE TABLE docs (id TEXT PRIMARY KEY, title TEXT)");
    if (withTable) {
      db.exec("CREATE TABLE concepts (slug TEXT PRIMARY KEY, title TEXT NOT NULL)");
      const ins = db.prepare("INSERT INTO concepts (slug, title) VALUES (?, ?)");
      for (const slug of slugs) ins.run(slug, slug);
    }
  } finally {
    db.close();
  }
}

async function noteFiles(vault: string): Promise<string[]> {
  return (await fs.readdir(path.join(vault, "notes")).catch(() => [])).sort();
}

async function headSha(vault: string): Promise<string> {
  return (await execFile("git", ["rev-parse", "HEAD"], { cwd: vault })).stdout.trim();
}

type Res = { id?: string; error?: string; message?: string };

describe("create_note refuses unknown concept slugs (#940)", () => {
  it("refuses a misspelled slug, names it, and writes and commits nothing", async () => {
    const { vault, config } = await makeVault();
    await seedIndex(vault, ["machine-learning"]);
    const before = await headSha(vault);
    const res = await create_note(
      vault, { owner: TEST_AGENT, title: "T", body: "b", concepts: ["machne-learning"] }, config,
    ) as Res;
    expect(res.error).toBe("VALIDATION_ERROR");
    expect(res.message).toContain('"machne-learning"');
    expect(res.message).toContain("list_concepts");
    expect(await noteFiles(vault)).toEqual([]);
    expect(await headSha(vault)).toBe(before);
  }, 30000);

  it("refuses the whole call when one of several slugs is unknown", async () => {
    const { vault, config } = await makeVault();
    await seedIndex(vault, ["machine-learning"]);
    const res = await create_note(
      vault, { owner: TEST_AGENT, title: "T", body: "b", concepts: ["machine-learning", "Nope Nope"] }, config,
    ) as Res;
    expect(res.error).toBe("VALIDATION_ERROR");
    expect(res.message).toContain('"nope-nope"');
    expect(res.message).not.toContain('"machine-learning"');
    expect(await noteFiles(vault)).toEqual([]);
  }, 30000);

  it.each([
    ["an exact slug", "machine-learning"],
    ["a differently cased and spaced spelling that normalizes to it", "Machine  Learning"],
  ])("accepts %s", async (_label, slug) => {
    const { vault, config } = await makeVault();
    await seedIndex(vault, ["machine-learning"]);
    const res = await create_note(
      vault, { owner: TEST_AGENT, title: "T", body: "b", concepts: [slug] }, config,
    ) as Res;
    expect(res.error).toBeUndefined();
    const written = parseNote(await fs.readFile(path.join(vault, res.id!), "utf-8"));
    expect(written.metadata.concepts).toEqual(["machine-learning"]);
  }, 30000);

  it("accepts an aliased duplicate slug, which has its own concepts row", async () => {
    const { vault, config } = await makeVault();
    await seedIndex(vault, ["ml", "machine-learning"]);
    const res = await create_note(
      vault, { owner: TEST_AGENT, title: "T", body: "b", concepts: ["ml"] }, config,
    ) as Res;
    expect(res.error).toBeUndefined();
  }, 30000);

  it.each([["concepts"], ["Concepts"]])(
    "accepts a slug whose concept file exists under %s/ although the index lags",
    async (dir) => {
      const { vault, config } = await makeVault(dir);
      await seedIndex(vault, []);
      await fs.mkdir(path.join(vault, dir, "sub"), { recursive: true });
      await fs.writeFile(path.join(vault, dir, "sub", "fresh-idea.md"), "---\ntitle: Fresh\n---\nb\n");
      await execFile("git", ["add", dir], { cwd: vault });
      await execFile("git", ["commit", "-m", "concept"], { cwd: vault });
      const res = await create_note(
        vault, { owner: TEST_AGENT, title: "T", body: "b", concepts: ["fresh-idea"] }, config,
      ) as Res;
      expect(res.error).toBeUndefined();
    },
    30000,
  );

  it("does not count a document outside the concept directory as a concept", async () => {
    const { vault, config } = await makeVault();
    await seedIndex(vault, []);
    await fs.mkdir(path.join(vault, "notes"), { recursive: true });
    await fs.writeFile(path.join(vault, "notes", "fresh-idea.md"), "---\ntitle: Fresh\n---\nb\n");
    await execFile("git", ["add", "notes"], { cwd: vault });
    await execFile("git", ["commit", "-m", "doc"], { cwd: vault });
    const res = await create_note(
      vault, { owner: TEST_AGENT, title: "T2", body: "b", concepts: ["fresh-idea"] }, config,
    ) as Res;
    expect(res.error).toBe("VALIDATION_ERROR");
  }, 30000);

  it.each([
    ["no index database", async () => undefined],
    ["an index without a concepts table", async (v: string) => seedIndex(v, [], false)],
  ])("accepts any slug when the index cannot answer: %s", async (_label, prepare) => {
    const { vault, config } = await makeVault();
    await prepare(vault);
    const res = await create_note(
      vault, { owner: TEST_AGENT, title: "T", body: "b", concepts: ["not-indexed-yet"] }, config,
    ) as Res;
    expect(res.error).toBeUndefined();
  }, 30000);

  it("is unaffected when no concepts are given", async () => {
    const { vault, config } = await makeVault();
    await seedIndex(vault, []);
    for (const concepts of [undefined, []] as Array<string[] | undefined>) {
      const res = await create_note(
        vault, { owner: TEST_AGENT, title: `T${concepts === undefined ? "a" : "b"}`, body: "b", concepts }, config,
      ) as Res;
      expect(res.error).toBeUndefined();
    }
  }, 30000);
});

describe("create_note writes each normalized concept slug once (#967)", () => {
  it("collapses spellings that normalize to the same slug, keeping first-occurrence order", async () => {
    const { vault, config } = await makeVault();
    await seedIndex(vault, ["ml", "machine-learning"]);
    const res = await create_note(
      vault,
      { owner: TEST_AGENT, title: "T", body: "b", concepts: ["ml", "Machine Learning", "ML", "machine-learning", "ml"] },
      config,
    ) as Res;
    expect(res.error).toBeUndefined();
    const written = parseNote(await fs.readFile(path.join(vault, res.id!), "utf-8"));
    expect(written.metadata.concepts).toEqual(["ml", "machine-learning"]);
  }, 30000);
});

// #975: the filesystem fallback covers the window between create_concept writing a
// concept file and the next ingest. The cases above use an empty index; these use an
// index that is populated but does not hold the new slug, which is the real window.
describe("a concept file the index does not hold yet is accepted (#975)", () => {
  it("create_note accepts an uncommitted concept file next to a populated index", async () => {
    const { vault, config } = await makeVault();
    await seedIndex(vault, ["machine-learning"]);
    await fs.mkdir(path.join(vault, "concepts"), { recursive: true });
    await fs.writeFile(path.join(vault, "concepts", "neural-net.md"), "---\ntitle: Neural Net\n---\nb\n");
    const res = await create_note(
      vault, { owner: TEST_AGENT, title: "T", body: "b", concepts: ["neural-net"] }, config,
    ) as Res;
    expect(res.error).toBeUndefined();
    const written = parseNote(await fs.readFile(path.join(vault, res.id!), "utf-8"));
    expect(written.metadata.concepts).toEqual(["neural-net"]);
  }, 30000);

  it("matches the file by its normalized stem", async () => {
    const { vault, config } = await makeVault();
    await seedIndex(vault, ["machine-learning"]);
    await fs.mkdir(path.join(vault, "concepts"), { recursive: true });
    await fs.writeFile(path.join(vault, "concepts", "Neural Net.md"), "---\ntitle: Neural Net\n---\nb\n");
    const res = await create_note(
      vault, { owner: TEST_AGENT, title: "T", body: "b", concepts: ["neural-net"] }, config,
    ) as Res;
    expect(res.error).toBeUndefined();
  }, 30000);

  it("still refuses a slug that has neither an index row nor a concept file", async () => {
    const { vault, config } = await makeVault();
    await seedIndex(vault, ["machine-learning"]);
    await fs.mkdir(path.join(vault, "concepts"), { recursive: true });
    await fs.writeFile(path.join(vault, "concepts", "neural-net.md"), "---\ntitle: Neural Net\n---\nb\n");
    const res = await create_note(
      vault, { owner: TEST_AGENT, title: "T", body: "b", concepts: ["neural-net", "other-thing"] }, config,
    ) as Res;
    expect(res.error).toBe("VALIDATION_ERROR");
    expect(res.message).toContain('"other-thing"');
    expect(res.message).not.toContain('"neural-net"');
  }, 30000);

  it("update_note accepts a patched slug that only a concept file holds", async () => {
    const { vault, config } = await makeVault();
    await fs.mkdir(path.join(vault, "notes"), { recursive: true });
    const id = "notes/plain.md";
    await fs.writeFile(path.join(vault, id), "---\ntitle: Plain\ndate: 2026-01-01\nstatus: draft\n---\nbody\n");
    await execFile("git", ["add", id], { cwd: vault });
    await execFile("git", ["commit", "-m", "plain"], { cwd: vault });
    await seedIndex(vault, ["machine-learning"]);
    await fs.mkdir(path.join(vault, "concepts"), { recursive: true });
    await fs.writeFile(path.join(vault, "concepts", "neural-net.md"), "---\ntitle: Neural Net\n---\nb\n");
    const res = await update_note(
      vault, { owner: TEST_AGENT, id, frontmatter_patch: { concepts: ["neural-net"] } }, config,
    ) as Res;
    expect(res.error).toBeUndefined();
    expect(parseNote(await fs.readFile(path.join(vault, id), "utf-8")).metadata.concepts).toEqual(["neural-net"]);
  }, 30000);
});

describe("update_note refuses unknown concept slugs in frontmatter_patch (#940)", () => {
  let vault: string;
  let config: Config;
  let id: string;

  beforeEach(async () => {
    ({ vault, config } = await makeVault());
    await fs.mkdir(path.join(vault, "notes"), { recursive: true });
    id = "notes/legacy.md";
    // A note that already carries a slug the index does not know.
    await fs.writeFile(
      path.join(vault, id),
      "---\ntitle: Legacy\ndate: 2026-01-01\nstatus: draft\nconcepts: [old-phantom]\n---\nbody\n",
    );
    await execFile("git", ["add", id], { cwd: vault });
    await execFile("git", ["commit", "-m", "legacy"], { cwd: vault });
    await seedIndex(vault, ["machine-learning"]);
  });

  const patch = (frontmatter_patch: Record<string, unknown>) =>
    update_note(vault, { owner: TEST_AGENT, id, frontmatter_patch }, config) as Promise<Res>;
  const conceptsOnDisk = async () =>
    parseNote(await fs.readFile(path.join(vault, id), "utf-8")).metadata.concepts;

  it("refuses a new unknown slug and leaves the file unchanged", async () => {
    const before = await fs.readFile(path.join(vault, id), "utf-8");
    const res = await patch({ concepts: ["machne-learning"] });
    expect(res.error).toBe("VALIDATION_ERROR");
    expect(res.message).toContain('"machne-learning"');
    expect(await fs.readFile(path.join(vault, id), "utf-8")).toBe(before);
  }, 30000);

  it("accepts known slugs", async () => {
    const res = await patch({ concepts: ["Machine Learning"] });
    expect(res.error).toBeUndefined();
    expect(await conceptsOnDisk()).toEqual(["machine-learning"]);
  }, 30000);

  it("keeps a slug the note already carries, so a legacy note stays editable", async () => {
    const res = await patch({ concepts: ["old-phantom", "machine-learning"] });
    expect(res.error).toBeUndefined();
    expect(await conceptsOnDisk()).toEqual(["old-phantom", "machine-learning"]);
  }, 30000);

  it("writes each normalized slug once and keeps first-occurrence order (#967)", async () => {
    const res = await patch({ concepts: ["Machine Learning", "machine-learning", "MACHINE  LEARNING"] });
    expect(res.error).toBeUndefined();
    expect(await conceptsOnDisk()).toEqual(["machine-learning"]);
  }, 30000);

  it("collapses a grandfathered slug repeated under two spellings (#967)", async () => {
    const res = await patch({ concepts: ["Old Phantom", "machine-learning", "old-phantom"] });
    expect(res.error).toBeUndefined();
    expect(await conceptsOnDisk()).toEqual(["old-phantom", "machine-learning"]);
  }, 30000);

  it("refuses a new unknown slug next to a kept one", async () => {
    const res = await patch({ concepts: ["old-phantom", "new-phantom"] });
    expect(res.error).toBe("VALIDATION_ERROR");
    expect(res.message).toContain('"new-phantom"');
    expect(res.message).not.toContain("old-phantom");
  }, 30000);

  it("does not look at concepts when the patch does not set them, or deletes them", async () => {
    expect((await patch({ status: "final" })).error).toBeUndefined();
    expect((await patch({ concepts: null })).error).toBeUndefined();
    expect(await conceptsOnDisk()).toBeUndefined();
  }, 30000);

  it("accepts any slug when the index cannot answer", async () => {
    await fs.rm(path.join(vault, ".schist"), { recursive: true, force: true });
    const res = await patch({ concepts: ["not-indexed-yet"] });
    expect(res.error).toBeUndefined();
  }, 30000);
});

describe("an index that cannot answer allows the write and says why only when it was unreadable (#940)", () => {
  async function createWith(prepare: (v: string) => Promise<void>) {
    const { vault, config } = await makeVault();
    await prepare(vault);
    const spy = jest.spyOn(console, "error").mockImplementation(() => undefined);
    try {
      const res = await create_note(
        vault, { owner: TEST_AGENT, title: "T", body: "b", concepts: ["not-indexed-yet"] }, config,
      ) as Res;
      return { res, logged: spy.mock.calls.map((c) => String(c[0])).filter((m) => m.includes("concept existence check")) };
    } finally {
      spy.mockRestore();
    }
  }

  it("is silent without a database or without a concepts table", async () => {
    expect((await createWith(async () => undefined)).logged).toEqual([]);
    expect((await createWith((v) => seedIndex(v, [], false))).logged).toEqual([]);
  }, 30000);

  it("logs the error once and allows the write when the database cannot be read", async () => {
    const { res, logged } = await createWith(async (v) => {
      await fs.mkdir(path.join(v, ".schist"), { recursive: true });
      await fs.writeFile(path.join(v, ".schist", "schist.db"), "this is not a sqlite database".repeat(20));
    });
    expect(res.error).toBeUndefined();
    expect(logged).toHaveLength(1);
    expect(logged[0]).toContain("could not be read");
  }, 30000);
});

describe("unreadable index states are reported, only a missing path is silent (#940)", () => {
  async function createWith(prepare: (v: string) => Promise<void>) {
    const { vault, config } = await makeVault();
    await prepare(vault);
    const spy = jest.spyOn(console, "error").mockImplementation(() => undefined);
    try {
      const res = await create_note(
        vault, { owner: TEST_AGENT, title: "T", body: "b", concepts: ["not-indexed-yet"] }, config,
      ) as Res;
      return { res, logged: spy.mock.calls.map((c) => String(c[0])).filter((m) => m.includes("concept existence check")) };
    } finally {
      spy.mockRestore();
    }
  }

  it("logs and allows the write when schist.db is a dangling symlink", async () => {
    const { res, logged } = await createWith(async (v) => {
      await fs.mkdir(path.join(v, ".schist"), { recursive: true });
      await fs.symlink(path.join(v, "nowhere.db"), path.join(v, ".schist", "schist.db"));
    });
    expect(res.error).toBeUndefined();
    expect(logged).toHaveLength(1);
  }, 30000);

  it("tryKnownConceptSlugs logs and returns null when .schist is a file, not a directory", async () => {
    const { vault } = await makeVault();
    await fs.writeFile(path.join(vault, ".schist"), "not a directory");
    const spy = jest.spyOn(console, "error").mockImplementation(() => undefined);
    try {
      expect(tryKnownConceptSlugs(vault, ["x"])).toBeNull();
      const logged = spy.mock.calls.map((c) => String(c[0])).filter((m) => m.includes("concept existence check"));
      expect(logged).toHaveLength(1);
      expect(logged[0]).toContain("ENOTDIR on .schist/schist.db");
      expect(logged[0]).not.toContain(vault);
    } finally {
      spy.mockRestore();
    }
  }, 30000);
});
