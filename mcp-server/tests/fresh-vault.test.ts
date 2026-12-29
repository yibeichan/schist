// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { execFileSync } from "child_process";
import * as fs from "fs";
import * as os from "os";
import * as path from "path";
import { fileURLToPath } from "url";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StdioClientTransport } from "@modelcontextprotocol/sdk/client/stdio.js";
import { localSchistWrapperScript } from "./local-schist-bin.js";

const serverRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

describe("a vault fresh from `schist init`", () => {
  let tmp: string;

  beforeEach(() => {
    tmp = fs.mkdtempSync(path.join(os.tmpdir(), "schist-fresh-vault-"));
  });

  afterEach(() => {
    fs.rmSync(tmp, { recursive: true, force: true });
  });

  test("starts the MCP server", async () => {
    const schist = path.join(tmp, "schist");
    fs.writeFileSync(schist, localSchistWrapperScript(path.resolve(serverRoot, "..")), { mode: 0o755 });
    const vault = path.join(tmp, "vault");
    execFileSync(schist, ["init", vault, "--identity", "local"], { stdio: "pipe" });

    const client = new Client({ name: "fresh-vault-test", version: "0" });
    const transport = new StdioClientTransport({
      command: process.execPath,
      args: [path.join(serverRoot, "dist", "index.js")],
      env: {
        PATH: process.env.PATH ?? "",
        HOME: tmp,
        SCHIST_VAULT_PATH: vault,
        SCHIST_AGENT_ID: "local",
        SCHIST_MEMORY_DB: path.join(tmp, "memory.db"),
      },
      stderr: "pipe",
    });
    try {
      // connect() rejects when the server exits instead of answering.
      await client.connect(transport);
      const { tools } = await client.listTools();
      expect(tools.map((t) => t.name)).toContain("create_note");
    } finally {
      await client.close();
    }
  }, 120_000);
});
