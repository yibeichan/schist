// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { beforeAll, describe, expect, it, jest } from "@jest/globals";
import Ajv from "ajv";
import * as fs from "fs/promises";
import * as os from "os";
import * as path from "path";
import { fileURLToPath } from "url";
import { loadVaultConfig, create_note, update_note } from "../src/tools.js";
import { writeWarnings, MAX_FILE_CALLS, type FileSystem } from "../src/write-warnings.js";
import { formatToolResult, OUTPUT_SCHEMAS } from "../src/output-contract.js";
import { TEST_AGENT, useWriteToolEnv, makeVault, commitNote, execFile } from "./write-tools-vault.js";
import { localIngestWrapperScript } from "./local-ingest-bin.js";

useWriteToolEnv();

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
let ingestBin = "";

beforeAll(async () => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), "schist-warn-bin-"));
  ingestBin = path.join(dir, "schist-ingest");
  await fs.writeFile(ingestBin, localIngestWrapperScript(repoRoot), { mode: 0o755 });
});

/** Build the index from the files now in the vault. The write tools' own
 * ingestion stays stubbed, so the index does not change after this. */
async function index(vault: string): Promise<void> {
  await fs.mkdir(path.join(vault, ".schist"), { recursive: true });
  await execFile(ingestBin, ["--vault", vault, "--db", path.join(vault, ".schist", "schist.db")]);
}

const CONCEPT = "concepts/attention.md";
const OTHER = "notes/2026-01-01-other.md";

async function vaultWithNotes(): Promise<string> {
  const vault = await makeVault();
  await commitNote(vault, CONCEPT, "---\ntitle: Attention\n---\nA definition.\n");
  // `stub` is named by a note and has no concept file.
  await commitNote(vault, OTHER, "---\ntitle: Other\nconcepts: [stub]\n---\nBody.\n");
  await index(vault);
  return vault;
}

type Written = { error?: string; id: string; warnings?: string[] };

async function create(vault: string, args: Partial<Parameters<typeof create_note>[1]>): Promise<Written> {
  const result = (await create_note(
    vault,
    { owner: TEST_AGENT, title: "New", body: "Body.", concepts: ["attention"], ...args },
    await loadVaultConfig(vault),
  )) as Written;
  expect(result).not.toHaveProperty("error");
  expect(result).toHaveProperty("id");
  return result;
}

describe("create_note warnings", () => {
  it("a clean write has no warnings field", async () => {
    const vault = await vaultWithNotes();
    const result = await create(vault, {
      body:
        `See [[attention]] [[Attention]] [[${OTHER}]] [[notes/2026-01-01-other]] [[${OTHER}#part]] ` +
        "[[#part]] `[[nowhere]]`",
      connections: [
        { type: "extends", target: OTHER },
        { type: "extends", target: CONCEPT },
        { type: "extends", target: "attention" },
        { type: "extends", target: "stub" },
        { type: "extends", target: "concepts/stub.md" },
      ],
    });
    expect(Object.keys(result).sort()).toEqual(["commitSha", "id", "path"]);
  }, 60000);

  it("warns about a note with no concepts and no connections, and still writes it", async () => {
    const vault = await vaultWithNotes();
    const result = await create(vault, { concepts: [] });
    expect(result.warnings).toEqual([expect.stringContaining("no concepts, no ## Connections")]);
    await expect(fs.readFile(path.join(vault, result.id), "utf-8")).resolves.toContain("Body.");
    const linked = await create(vault, { title: "Linked", concepts: [], connections: [{ type: "extends", target: OTHER }] });
    expect(linked.warnings).toBeUndefined();
  }, 60000);

  it("names a wikilink and a connection target that match nothing", async () => {
    const vault = await vaultWithNotes();
    const result = await create(vault, {
      body: "See [[nowhere]] [[nowhere]] [[other]]",
      connections: [{ type: "extends", target: "notes/gone.md" }],
    });
    expect(result.warnings).toEqual([
      'connection target "notes/gone.md" matches no note or concept: use a note id or concept slug',
      'wikilink "nowhere" matches no note or concept: use a note id or concept slug',
      'wikilink "other" matches no note or concept: use a note id or concept slug',
    ]);
  }, 60000);

  it("names the existing concept or note a connection target nearly matches", async () => {
    const vault = await vaultWithNotes();
    const result = await create(vault, {
      connections: [
        { type: "extends", target: "Attention" },
        { type: "extends", target: "concepts/Attention.md" },
        { type: "extends", target: "notes/2026-01-01-other" },
      ],
    });
    expect(result.warnings).toEqual([
      'connection target "Attention" matches no note or concept: write "attention"',
      'connection target "concepts/Attention.md" matches no note or concept: write "concepts/attention.md"',
      `connection target "notes/2026-01-01-other" matches no note or concept: write "${OTHER}"`,
    ]);
  }, 60000);

  it("warns about a concept that has no file, once", async () => {
    const vault = await vaultWithNotes();
    const result = await create(vault, { concepts: ["Attention", "stub"] });
    expect(result.warnings).toEqual(['concept "stub" has no concept file: create it with create_concept']);
  }, 60000);

  it("knows a concept file written after the index, and one named apart from its slug", async () => {
    const vault = await vaultWithNotes();
    await commitNote(vault, "concepts/deep/renamed.md", "---\nconcept: keyed\ntitle: Keyed\n---\nDefined.\n");
    await index(vault);
    await commitNote(vault, "concepts/fresh.md", "---\ntitle: Fresh\n---\nDefined.\n");
    const later = await commitNote(vault, "notes/2026-01-02-later.md", "---\ntitle: Later\n---\nBody.\n");
    const result = await create(vault, { concepts: ["fresh", "keyed"], body: `[[fresh]] [[${later}]]` });
    expect(result.warnings).toBeUndefined();
  }, 60000);

  it("reports a link that could name either a concept or a note", async () => {
    const vault = await vaultWithNotes();
    await commitNote(vault, "Attention.md", "---\ntitle: Root\n---\nBody.\n");
    await index(vault);
    const result = await create(vault, { body: "[[Attention]]" });
    expect(result.warnings).toEqual([expect.stringContaining('wikilink "Attention" names both')]);
  }, 60000);

  it("treats a target outside the read grant like a missing one", async () => {
    const vault = await vaultWithNotes();
    await commitNote(vault, "private/secret.md", "---\ntitle: Secret\n---\nBody.\n");
    await fs.writeFile(
      path.join(vault, "schist.yaml"),
      "name: T\nwrite_branch: drafts\ndirectories: [notes, concepts, private]\nstatuses: [draft]\nconnection_types: [extends]\n",
    );
    await index(vault);
    const body = "See [[private/secret.md]] [[private/Secret]] [[private/absent.md]]";
    const connections = [{ type: "extends", target: "private/secret" }];
    const open = await create(vault, { title: "Open", body, connections });
    expect(open.warnings).toEqual([
      'connection target "private/secret" matches no note or concept: write "private/secret.md"',
      expect.stringContaining('"private/Secret"'),
      expect.stringContaining('"private/absent.md"'),
    ]);

    await fs.writeFile(
      path.join(vault, "vault.yaml"),
      [
        "vault_version: 1",
        "name: T",
        "scope_convention: flat",
        "participants:",
        `  - name: ${TEST_AGENT}`,
        "    type: spoke",
        "    default_scope: global",
        "access:",
        `  ${TEST_AGENT}:`,
        "    read: [notes, concepts]",
        "    write: ['*']",
        "",
      ].join("\n"),
    );
    const limited = await create(vault, { title: "Limited", body, connections });
    expect(limited.warnings).toEqual(
      ["private/secret", "private/secret.md", "private/Secret", "private/absent.md"].map((target, i) =>
        `${i === 0 ? "connection target" : "wikilink"} "${target}" matches no note or concept: ` +
        "use a note id or concept slug"),
    );
  }, 60000);

  it("escapes and shortens echoed targets and caps the number of warnings", async () => {
    const vault = await vaultWithNotes();
    const result = await create(vault, {
      body: `[[a\u202eb\u2028c\u001b]] [[${"x".repeat(5000)}]] ` +
        Array.from({ length: 30 }, (_, i) => `[[gone-${i}]]`).join(" "),
    });
    const warnings = result.warnings!;
    expect(warnings).toHaveLength(11);
    expect(warnings[0]).toContain('"a\\u{202e}b\\u{2028}c\\u001b"');
    expect(warnings[1]).toContain(`"${"x".repeat(80)}…"`);
    expect(warnings[10]).toContain("more warnings not shown");
    for (const w of warnings) expect(w.length).toBeLessThan(200);
  }, 60000);

  it("writes without link warnings when the index is missing or unreadable", async () => {
    const vault = await makeVault();
    const missing = await create(vault, { concepts: [] });
    expect(missing.warnings).toEqual([expect.stringContaining("no concepts")]);
    // With a wikilink and no index, whether the note is linked is unknown.
    const unknown = await create(vault, { title: "Unknown", concepts: [], body: "See [[nowhere]]" });
    expect(unknown.warnings).toBeUndefined();

    await fs.mkdir(path.join(vault, ".schist"), { recursive: true });
    await fs.writeFile(path.join(vault, ".schist", "schist.db"), "not a database");
    const log = jest.spyOn(console, "error").mockImplementation(() => {});
    try {
      const broken = await create(vault, { title: "Broken", body: "[[nowhere]]" });
      expect(broken.warnings).toBeUndefined();
      expect(log).toHaveBeenCalledWith(expect.stringContaining("link warnings skipped"));
    } finally {
      log.mockRestore();
    }
  }, 60000);
});

describe("update_note warnings", () => {
  it("reports the written note, and satisfies the output schema", async () => {
    const vault = await vaultWithNotes();
    const config = await loadVaultConfig(vault);
    const result = (await update_note(vault, { owner: TEST_AGENT, id: OTHER, body: "[[nowhere]]" }, config)) as Written;
    expect(result.warnings).toEqual([
      'concept "stub" has no concept file: create it with create_concept',
      'wikilink "nowhere" matches no note or concept: use a note id or concept slug',
    ]);
    const check = new Ajv().compile(OUTPUT_SCHEMAS.update_note);
    expect(check((formatToolResult("update_note", result) as { structuredContent: unknown }).structuredContent)).toBe(true);
  }, 60000);

  it("does not report a note's link to itself, or ask a concept node for concepts", async () => {
    const vault = await vaultWithNotes();
    const config = await loadVaultConfig(vault);
    const own = (await update_note(
      vault,
      {
        owner: TEST_AGENT,
        id: OTHER,
          body: `See [[${OTHER}]] [[notes/2026-01-01-other#x]]\n\n## Connections\n- extends: notes/2026-01-01-other\n`,
        frontmatter_patch: { concepts: ["attention"] },
      },
      config,
    )) as Written;
    expect(own.warnings).toBeUndefined();
    const concept = (await update_note(
      vault, { owner: TEST_AGENT, id: CONCEPT, body: "Redefined. [[attention]]" }, config,
    )) as Written;
    expect(concept.error).toBeUndefined();
    expect(concept.warnings).toBeUndefined();
  }, 60000);
});

const READ_NOTES_AND_CONCEPTS = [
  "vault_version: 1",
  "name: T",
  "scope_convention: flat",
  "participants:",
  `  - name: ${TEST_AGENT}`,
  "    type: spoke",
  "    default_scope: global",
  "access:",
  `  ${TEST_AGENT}:`,
  "    read: [notes, concepts]",
  "    write: ['*']",
  "",
].join("\n");

/** The warnings for `body` and `rest` of a note, and the file calls made. */
async function check(
  vault: string,
  body: string,
  options: { concepts?: string[]; files?: FileSystem } = {},
): Promise<{ warnings: string[]; lstat: string[]; readdir: string[] }> {
  const real: FileSystem = options.files ?? {
    lstat: (file) => fs.lstat(file),
    readdir: (dir) => fs.readdir(dir, { withFileTypes: true }),
  };
  const lstat: string[] = [];
  const readdir: string[] = [];
  const warnings = await writeWarnings({
    vaultRoot: vault,
    directories: ["notes", "concepts", "private"],
    owner: TEST_AGENT,
    id: "notes/2026-02-01-new.md",
    content: `---\ntitle: New\nconcepts: [${(options.concepts ?? []).join(", ")}]\n---\n${body}`,
    normalizeSlug: (s) => s.toLowerCase(),
    files: {
      lstat: (file) => (lstat.push(file), real.lstat(file)),
      readdir: (dir) => (readdir.push(dir), real.readdir(dir)),
    },
  });
  return { warnings, lstat, readdir };
}

describe("read grants", () => {
  it("gives the same warnings and hints for a hidden target as for an absent one", async () => {
    const body =
      "See [[stubsecret]] [[keyed-secret]] [[Stubsecret]] [[private/p.md]]\n\n## Connections\n" +
      "- extends: Keyed-Secret\n- extends: Stubsecret\n- extends: concepts/stubsecret.md\n";
    const results: string[][] = [];
    for (const hidden of [true, false]) {
      const vault = await vaultWithNotes();
      if (hidden) {
        await commitNote(vault, "private/p.md", "---\ntitle: P\nconcepts: [stubsecret]\n---\nBody.\n");
        await commitNote(vault, "private/k.md", "---\nconcept: keyed-secret\ntitle: K\n---\nDefined.\n");
      }
      await fs.writeFile(
        path.join(vault, "schist.yaml"),
        "name: T\ndirectories: [notes, concepts, private]\nstatuses: [draft]\nconnection_types: [extends]\n",
      );
      await fs.writeFile(path.join(vault, "vault.yaml"), READ_NOTES_AND_CONCEPTS);
      await index(vault);
      results.push((await check(vault, body, { concepts: ["stubsecret", "keyed-secret"] })).warnings);
    }
    expect(results[0]).toEqual(results[1]);
    expect(results[1]).toHaveLength(8);
    expect(results[1].join()).not.toContain("write ");
  }, 60000);
});

describe("file lookups", () => {
  it("makes none for heading links, and a bounded number whatever the note holds", async () => {
    const vault = await vaultWithNotes();
    const headings = Array.from({ length: 300 }, (_, i) => `[[#h${i}]]`).join(" ");
    const own = await check(vault, `See ${headings}`, { concepts: ["attention"] });
    expect([own.warnings, own.lstat, own.readdir]).toEqual([[], [], []]);

    const missing = Array.from({ length: 2000 }, (_, i) => `[[gone-${i}]] [[notes/gone-${i}#x]]`).join(" ");
    const many = await check(vault, `See ${missing}`);
    expect(many.warnings).toHaveLength(11);
    expect(many.lstat.length).toBeGreaterThan(0);
    // No more than the ten warnings and the one that shows there are more need.
    expect(many.lstat.length + many.readdir.length).toBeLessThanOrEqual(11 * 6);

    // Files the index does not hold yet count against the limit, not the cap.
    for (let i = 0; i < 300; i++) await fs.writeFile(path.join(vault, `notes/late-${i}.md`), "x");
    const late = await check(vault, `See ${Array.from({ length: 300 }, (_, i) => `[[notes/late-${i}]]`).join(" ")}`);
    expect(late.warnings).toEqual([]);
    expect(late.lstat.length + late.readdir.length).toBe(MAX_FILE_CALLS);
    expect(late.readdir).toHaveLength(2);
  }, 60000);

  it("takes a file only in the spelling of its directory entry", async () => {
    const vault = await vaultWithNotes();
    await fs.writeFile(path.join(vault, "notes/late.md"), "x");
    // A case-insensitive file system: lstat finds the file under any spelling.
    const files: FileSystem = {
      lstat: (file) => fs.lstat(file.replace("Late.md", "late.md").replace("/Notes/", "/notes/")),
      readdir: (dir) => fs.readdir(dir, { withFileTypes: true }),
    };
    const result = await check(vault, "See [[notes/Late]] [[notes/late]]\n\n## Connections\n- extends: notes/Late.md\n", { files });
    expect(result.warnings).toEqual([
      expect.stringContaining('connection target "notes/Late.md" matches no'),
      expect.stringContaining('wikilink "notes/Late" matches no'),
    ]);
  }, 60000);

  it("takes no README, path out of normal form, or file through a symlink", async () => {
    const vault = await vaultWithNotes();
    await fs.writeFile(path.join(vault, "notes/README.md"), "x");
    await fs.writeFile(path.join(vault, "notes/late.md"), "x");
    await fs.symlink(path.join(vault, "notes"), path.join(vault, "notes/linked"));
    const targets = ["notes/README.md", "notes/README", "notes//late.md", "notes/./late.md", "notes/linked/late.md"];
    const result = await check(vault, `See ${targets.map((t) => `[[${t}]]`).join(" ")}`, { concepts: ["attention"] });
    expect(result.warnings).toEqual(targets.map((t) => expect.stringContaining(`"${t}" matches no`)));
    const odd = await check(vault, "See [[notes//late.md]] [[notes/./late.md]]", { concepts: ["attention"] });
    expect([odd.warnings.length, odd.lstat]).toEqual([2, []]);
  }, 60000);
});

describe("a note linked only by wikilinks", () => {
  it("is not reported as unlinked when one resolves to something else", async () => {
    const vault = await vaultWithNotes();
    expect((await check(vault, `See [[${OTHER}]] [[attention]]`)).warnings).toEqual([]);
    for (const body of ["See [[nowhere]]", "See [[notes/2026-02-01-new]] [[#part]]"]) {
      const result = await check(vault, body);
      expect(result.warnings[0]).toContain("no concepts, no ## Connections");
      expect(result.warnings.filter((w) => w.includes('"#'))).toEqual([]);
    }
    // Nor is a file looked for when the note's only links are headings.
    const headings = await check(vault, "See [[#one]] [[#two]]");
    expect([headings.warnings.length, headings.lstat]).toEqual([1, []]);
  }, 60000);
});
