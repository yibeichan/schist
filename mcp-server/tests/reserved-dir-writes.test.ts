// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

// The write tools refuse a path that resolves into .git or .schist, through a
// symlinked parent directory too, before anything is written.

import * as fs from "fs/promises";
import * as path from "path";
import * as os from "os";
import { add_connection, delete_note, loadVaultConfig, update_note } from "../src/tools.js";
import { deleteNote, writeNote } from "../src/git-writer.js";
import { commitNote, execFile, makeVault, TEST_AGENT, useWriteToolEnv } from "./write-tools-vault.js";

useWriteToolEnv();

const NOTE = "---\ntitle: In\n---\n\nBody\n";
const RESERVED = [".git", ".schist", ".GIT"];

async function vaultWithLink(reserved: string, vault?: string) {
  vault ??= await makeVault();
  await fs.mkdir(path.join(vault, reserved), { recursive: true });
  await fs.writeFile(path.join(vault, reserved, "in.md"), NOTE, "utf-8");
  await fs.mkdir(path.join(vault, "notes"), { recursive: true });
  await fs.symlink(`../${reserved}`, path.join(vault, "notes", "d"));
  await execFile("git", ["add", "notes/d"], { cwd: vault });
  await execFile("git", ["commit", "-m", "link"], { cwd: vault });
  return { vault, config: await loadVaultConfig(vault) };
}

describe.each(RESERVED)("writes through a directory link into %s", (reserved) => {
  const id = "notes/d/in.md";
  const untouched = async (vault: string) =>
    expect(await fs.readFile(path.join(vault, reserved, "in.md"), "utf-8")).toBe(NOTE);

  it("update_note is refused", async () => {
    const { vault, config } = await vaultWithLink(reserved);
    const res = await update_note(vault, { owner: TEST_AGENT, id, body: "new" }, config);
    expect(res).toMatchObject({ error: "PATH_TRAVERSAL" });
    await untouched(vault);
  });

  it("add_connection is refused", async () => {
    const { vault, config } = await vaultWithLink(reserved);
    const res = await add_connection(
      vault, { owner: TEST_AGENT, source: id, target: "notes/x.md", type: "extends" }, config);
    expect(res).toMatchObject({ error: "PATH_TRAVERSAL" });
    await untouched(vault);
  });

  it("delete_note fails and leaves the file", async () => {
    const { vault, config } = await vaultWithLink(reserved);
    const res = await delete_note(vault, { owner: TEST_AGENT, id }, config);
    expect(res).toHaveProperty("error");
    await untouched(vault);
  });

  it("delete_note removes a link to the file, not the file", async () => {
    const { vault, config } = await vaultWithLink(reserved);
    const link = path.join(vault, "notes", "leaf.md");
    await fs.symlink(`../${reserved}/in.md`, link);
    await execFile("git", ["add", "notes/leaf.md"], { cwd: vault });
    await execFile("git", ["commit", "-m", "leaf link"], { cwd: vault });
    const res = await delete_note(vault, { owner: TEST_AGENT, id: "notes/leaf.md" }, config);
    expect(res).toMatchObject({ deleted: true });
    await expect(fs.lstat(link)).rejects.toMatchObject({ code: "ENOENT" });
    await untouched(vault);
  });

  it("a cascade repair through the link is refused and rolled back", async () => {
    const { vault } = await vaultWithLink(reserved);
    await commitNote(vault, "notes/gone.md", NOTE);
    await expect(deleteNote(vault, "notes/gone.md", "gone", TEST_AGENT,
      [{ relPath: id, transform: (current) => current + "repaired\n" }]))
      .rejects.toMatchObject({ error: "PATH_TRAVERSAL" });
    await untouched(vault);
    expect(await fs.readFile(path.join(vault, "notes", "gone.md"), "utf-8")).toBe(NOTE);
  });

  it("a new note creates no directory there", async () => {
    const { vault } = await vaultWithLink(reserved);
    await expect(writeNote(vault, "notes/d/sub/n.md", NOTE, "n", TEST_AGENT, { exclusive: true }))
      .rejects.toMatchObject({ error: "PATH_TRAVERSAL" });
    await expect(fs.stat(path.join(vault, reserved, "sub"))).rejects.toMatchObject({ code: "ENOENT" });
  });
});

it("a vault under a .schist directory, reached through a symlink, is still writable", async () => {
  const base = await fs.mkdtemp(path.join(os.tmpdir(), "schist-reserved-"));
  try {
    const real = path.join(base, ".schist", "vault");
    await fs.mkdir(path.dirname(real), { recursive: true });
    await fs.rename(await makeVault(), real);
    const alias = path.join(base, "alias");
    await fs.symlink(real, alias);
    await commitNote(alias, "notes/a.md", NOTE);
    const config = await loadVaultConfig(alias);
    const res = await update_note(alias, { owner: TEST_AGENT, id: "notes/a.md", body: "new body" }, config);
    expect(res).not.toHaveProperty("error");
    expect(await fs.readFile(path.join(real, "notes", "a.md"), "utf-8")).toContain("new body");
  } finally {
    await fs.rm(base, { recursive: true, force: true });
  }
});
