// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import * as fs from "fs/promises";
import * as path from "path";
import { loadVaultConfig, update_note, get_note } from "../src/tools.js";
import { parseNote } from "../src/markdown-parser.js";
import { TEST_AGENT, useWriteToolEnv, makeVault, commitNote } from "./write-tools-vault.js";

// update_note returns connectionsWarning when its write succeeded but the
// note's Connections section is one the index will not read, and get_note on
// the same note reports connections_warning. (The field names differ today;
// this pins each tool's current name.)

useWriteToolEnv();

describe("update_note connectionsWarning on a successful write", () => {
  test("a section that was readable and becomes unreadable warns, in update_note and in get_note", async () => {
    const vault = await makeVault();
    const config = await loadVaultConfig(vault);
    const rel = await commitNote(
      vault,
      "notes/2026-11-20-conn.md",
      "---\ntitle: Conn\n---\nProse.\n\n## Connections\n\n- extends: notes/a.md\n",
    );
    expect(parseNote(await fs.readFile(path.join(vault, rel), "utf-8")).connections).toHaveLength(1);

    const res = (await update_note(
      vault,
      { owner: TEST_AGENT, id: rel, body: "Prose.\n\n## Connections\n> - extends: notes/a.md\n" },
      config,
    )) as { error?: string; updated?: boolean; connectionsWarning?: string };
    expect(res.error).toBeUndefined();
    expect(res.updated).toBe(true);
    expect(typeof res.connectionsWarning).toBe("string");
    expect(res.connectionsWarning).toContain("a block quote in the Connections section");

    // The write landed and indexes no connections.
    const written = await fs.readFile(path.join(vault, rel), "utf-8");
    expect(written).toContain("> - extends: notes/a.md");
    expect(parseNote(written).connections).toEqual([]);

    const got = (await get_note(vault, { id: rel }, config)) as {
      error?: string; connections: unknown[]; connections_warning?: string;
    };
    expect(got.error).toBeUndefined();
    expect(got.connections).toEqual([]);
    expect(got.connections_warning).toContain("a block quote in the Connections section");
  }, 30000);

  test("a readable Connections section returns no warning", async () => {
    const vault = await makeVault();
    const config = await loadVaultConfig(vault);
    const rel = await commitNote(vault, "notes/2026-11-20-ok.md", "---\ntitle: Ok\n---\nOld.\n");
    const res = (await update_note(
      vault,
      { owner: TEST_AGENT, id: rel, body: "Prose.\n\n## Connections\n\n- extends: notes/a.md\n" },
      config,
    )) as Record<string, unknown>;
    expect(res.updated).toBe(true);
    expect(res).not.toHaveProperty("connectionsWarning");
  }, 30000);
});
