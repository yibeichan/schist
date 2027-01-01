// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * MCP's inReservedDir and the CLI's ingest.in_skipped_dir must agree on which
 * resolved paths lie in git's or schist's own directory.
 * schema/reserved-dir-parity.json is consumed here and by
 * cli/tests/test_ingest.py.
 */
import { readFileSync } from "node:fs";
import * as fs from "node:fs/promises";
import * as os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import Database from "better-sqlite3";
import { inReservedDir } from "../src/git-writer.js";
import { create_note } from "../src/tools.js";

const here = path.dirname(fileURLToPath(import.meta.url));
const cases = JSON.parse(
  readFileSync(path.resolve(here, "..", "..", "schema", "reserved-dir-parity.json"), "utf-8"),
) as { path: string; reserved: boolean }[];

describe("reserved directory parity", () => {
  test.each(cases)("$path", (c) => {
    expect(inReservedDir("/vault", path.join("/vault", c.path))).toBe(c.reserved);
  });
});

// Ingest indexes nothing below these directories, so a file there cannot make
// its stem a known concept slug.
describe("a concept file in a reserved directory of any case", () => {
  beforeAll(() => { process.env.SCHIST_AGENT_ID = "test-agent"; });
  afterAll(() => { delete process.env.SCHIST_AGENT_ID; });

  test.each([".git", ".GIT", ".Schist", ".\u017fchist", ".schi\ufb06"])("concepts/%s/x.md does not define x", async (dir) => {
    const vault = await fs.mkdtemp(path.join(os.tmpdir(), "schist-reserved-"));
    try {
      await fs.mkdir(path.join(vault, "concepts", dir), { recursive: true });
      await fs.writeFile(path.join(vault, "concepts", dir, "x.md"), "# x\n");
      await fs.mkdir(path.join(vault, ".schist"), { recursive: true });
      const db = new Database(path.join(vault, ".schist", "schist.db"));
      db.exec("CREATE TABLE docs (id TEXT PRIMARY KEY, title TEXT)");
      db.exec("CREATE TABLE concepts (slug TEXT PRIMARY KEY, title TEXT NOT NULL)");
      db.close();
      const config = { directories: ["notes", "concepts"] } as Parameters<typeof create_note>[2];
      const res = await create_note(
        vault, { owner: "test-agent", title: "T", body: "b", concepts: ["x"] }, config,
      ) as { message?: string };
      expect(res.message).toContain('unknown concept slugs: "x"');
    } finally {
      await fs.rm(vault, { recursive: true, force: true });
    }
  });
});
