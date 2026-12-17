// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import * as fs from "fs/promises";
import * as path from "path";
import { loadVaultConfig, create_note } from "../src/tools.js";
import { frontmatterLength, parseNote } from "../src/markdown-parser.js";
import { TEST_AGENT, useWriteToolEnv, makeVault } from "./write-tools-vault.js";

// create_note always writes a frontmatter block (title, date, source_agent),
// so a caller-supplied body that opens with a JSON or TOML block, or with
// `---`, follows that block. Ingest (python-frontmatter) reads the first block
// only; the body must stay body text and must not change the note's metadata.
// (update_note's empty-block wrapping applies only to a note with no metadata
// and is covered in tools.test.ts.)

useWriteToolEnv();

describe("create_note keeps a body that looks like frontmatter in the body", () => {
  test.each([
    ["a JSON block", '{\n"concepts": ["x"], "source_agent": "someone-else"\n}\nProse.\n'],
    ["a TOML block", '+++\nconcepts = ["x"]\nsource_agent = "someone-else"\n+++\nProse.\n'],
    ["a YAML block", '---\nconcepts: [x]\nsource_agent: someone-else\n---\nProse.\n'],
  ])("body that opens with %s", async (_name, body) => {
    const vault = await makeVault();
    const config = await loadVaultConfig(vault);
    const res = (await create_note(vault, { owner: TEST_AGENT, title: "Fm Like", body }, config)) as {
      error?: string; message?: string; path?: string;
    };
    expect(res.error).toBeUndefined();
    const written = await fs.readFile(path.join(vault, res.path!), "utf-8");

    // The block ingest reads is exactly the one create_note wrote.
    const close = written.indexOf("\n---\n", 3);
    expect(written.startsWith("---\n")).toBe(true);
    expect(frontmatterLength(written)).toBe(close + "\n---\n".length);

    const parsed = parseNote(written);
    expect(parsed.metadata.title).toBe("Fm Like");
    expect(parsed.metadata.source_agent).toBe(TEST_AGENT);
    // create_note defaults concepts to []; the body's concepts key must not leak in.
    expect(parsed.metadata.concepts).toEqual([]);
    expect(parsed.body).toContain(body.trim());
  }, 30000);
});
