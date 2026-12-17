// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import * as fs from "fs/promises";
import * as path from "path";
import { loadVaultConfig, update_note } from "../src/tools.js";
import { TEST_AGENT, useWriteToolEnv, makeVault, commitNote, execFile } from "./write-tools-vault.js";

// A JSON or TOML block at the top of a note is frontmatter to ingest
// (python-frontmatter) but not to gray-matter, which update_note rewrites
// with. The tool must refuse, through the tool call path, and leave the file
// as it was. tools.test.ts covers five-dash fences, a leading blank line and
// a BOM; this adds the two other openers frontmatterSplitMismatch knows.

useWriteToolEnv();

describe("update_note refuses notes whose JSON or TOML opener ingest reads as frontmatter", () => {
  test.each([
    ["a JSON block opener", '{\n"title": "T","concepts": ["x"],"source_agent": "a"\n}\nbody\n'],
    ["a TOML block opener", '+++\ntitle = "T"\nconcepts = ["x"]\n+++\nbody\n'],
  ])("update_note refuses a note that opens with %s", async (_name, original) => {
    const vault = await makeVault();
    const config = await loadVaultConfig(vault);
    const rel = await commitNote(vault, "notes/2026-11-20-opener.md", original);
    const head = (await execFile("git", ["rev-parse", "HEAD"], { cwd: vault })).stdout;

    for (const args of [{ frontmatter_patch: { status: "draft" } }, { body: "New body.\n" }]) {
      const res = (await update_note(vault, { owner: TEST_AGENT, id: rel, ...args }, config)) as {
        error: string; message: string;
      };
      expect(res.error).toBe("VALIDATION_ERROR");
      expect(res.message).toMatch(/^update_note refused: .*frontmatter.*Nothing was written\.$/);
      expect(await fs.readFile(path.join(vault, rel), "utf-8")).toBe(original);
      expect((await execFile("git", ["rev-parse", "HEAD"], { cwd: vault })).stdout).toBe(head);
    }
  }, 30000);
});
