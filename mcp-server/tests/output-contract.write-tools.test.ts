// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { describe, expect, it } from "@jest/globals";
import Ajv from "ajv";
import {
  loadVaultConfig, create_note, create_concept, update_note, delete_note, add_connection,
} from "../src/tools.js";
import { formatToolResult, OUTPUT_SCHEMAS } from "../src/output-contract.js";
import { TEST_AGENT, useWriteToolEnv, makeVault, commitNote } from "./write-tools-vault.js";

// output-contract.test.ts only compiles each schema. These tests run each
// write handler on valid input, format the result as the server does, and
// validate structuredContent against the advertised outputSchema, as
// get-note-output-contract.test.ts does for get_note. A field renamed in a
// handler (commitSha to sha, say) then fails here instead of at an MCP client.

useWriteToolEnv();

function validate(tool: string, result: unknown): { valid: boolean; errors: string } {
  const response = formatToolResult(tool, result) as { structuredContent?: unknown; isError?: boolean };
  expect(response.isError).toBeFalsy();
  expect(response.structuredContent).toBeDefined();
  const check = new Ajv().compile(OUTPUT_SCHEMAS[tool]);
  const valid = check(response.structuredContent) as boolean;
  return { valid, errors: JSON.stringify(check.errors) };
}

describe("write-tool results satisfy their output schemas", () => {
  it("create_note", async () => {
    const vault = await makeVault();
    const config = await loadVaultConfig(vault);
    const result = await create_note(vault, { owner: TEST_AGENT, title: "Contract", body: "Body.\n" }, config);
    expect(result).toHaveProperty("commitSha");
    expect(validate("create_note", result)).toEqual({ valid: true, errors: "null" });
  }, 30000);

  it("create_note with a connectionsWarning", async () => {
    const vault = await makeVault();
    const config = await loadVaultConfig(vault);
    const result = await create_note(
      vault,
      { owner: TEST_AGENT, title: "Quote", body: "Prose.\n\n## Connections\n> - extends: notes/a.md\n" },
      config,
    );
    expect(result).toHaveProperty("connectionsWarning");
    expect(validate("create_note", result)).toEqual({ valid: true, errors: "null" });
  }, 30000);

  it("create_concept", async () => {
    const vault = await makeVault();
    const config = await loadVaultConfig(vault);
    const result = await create_concept(
      vault,
      { owner: TEST_AGENT, slug: "contract", title: "Contract", body: "A definition.\n" },
      config,
    );
    expect(result).toHaveProperty("commitSha");
    expect(validate("create_concept", result)).toEqual({ valid: true, errors: "null" });
  }, 30000);

  it("update_note", async () => {
    const vault = await makeVault();
    const config = await loadVaultConfig(vault);
    const rel = await commitNote(vault, "notes/2026-11-20-upd.md", "---\ntitle: Upd\n---\nOld.\n");
    const result = await update_note(vault, { owner: TEST_AGENT, id: rel, body: "New.\n" }, config);
    expect(result).toMatchObject({ updated: true });
    expect(validate("update_note", result)).toEqual({ valid: true, errors: "null" });
  }, 30000);

  it("update_note with a connectionsWarning", async () => {
    const vault = await makeVault();
    const config = await loadVaultConfig(vault);
    const rel = await commitNote(vault, "notes/2026-11-20-upd-warn.md", "---\ntitle: Upd\n---\nOld.\n");
    const result = await update_note(
      vault,
      { owner: TEST_AGENT, id: rel, body: "Prose.\n\n## Connections\n> - extends: notes/a.md\n" },
      config,
    );
    expect(result).toHaveProperty("connectionsWarning");
    expect(validate("update_note", result)).toEqual({ valid: true, errors: "null" });
  }, 30000);

  it("delete_note", async () => {
    const vault = await makeVault();
    const config = await loadVaultConfig(vault);
    const rel = await commitNote(vault, "notes/2026-11-20-del.md", "---\ntitle: Del\n---\nBody.\n");
    const result = await delete_note(vault, { owner: TEST_AGENT, id: rel }, config);
    expect(result).toMatchObject({ deleted: true });
    expect(validate("delete_note", result)).toEqual({ valid: true, errors: "null" });
  }, 30000);

  it("add_connection", async () => {
    const vault = await makeVault();
    const config = await loadVaultConfig(vault);
    const rel = await commitNote(vault, "notes/2026-11-20-src.md", "---\ntitle: Src\n---\nBody.\n");
    const result = await add_connection(
      vault,
      { owner: TEST_AGENT, source: rel, target: "notes/2026-11-20-dst.md", type: "extends" },
      config,
    );
    expect(result).toHaveProperty("commitSha");
    expect(validate("add_connection", result)).toEqual({ valid: true, errors: "null" });
  }, 30000);

  // Positive control: the check above can fail when a field is renamed.
  it("a renamed commitSha fails validation", async () => {
    const vault = await makeVault();
    const config = await loadVaultConfig(vault);
    const result = (await create_note(vault, { owner: TEST_AGENT, title: "Renamed", body: "x" }, config)) as Record<string, unknown>;
    const { commitSha, ...rest } = result;
    const drifted = { ...rest, sha: commitSha };
    expect(validate("create_note", drifted).valid).toBe(false);
  }, 30000);
});
