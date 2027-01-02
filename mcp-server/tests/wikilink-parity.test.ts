// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { describe, expect, it } from "@jest/globals";
import * as fs from "fs";
import { wikilinkTargets, resolveWikilink } from "../src/wikilinks.js";

// The cases cli/tests/test_graph_links.py runs against ingest.
const PARITY = JSON.parse(
  fs.readFileSync(new URL("../../schema/wikilink-parity.json", import.meta.url), "utf-8"),
) as {
  targets: { name: string; body: string; targets: string[] }[];
  resolution: {
    docs: string[];
    concepts: string[];
    cases: { name: string; source: string; linked: string[]; body: string; edges: string[] }[];
  };
};

describe("wikilink targets match the shared cases", () => {
  it.each(PARITY.targets)("$name", ({ body, targets }) => {
    expect(wikilinkTargets(body)).toEqual(targets);
  });
});

describe("wikilink resolution matches the shared cases", () => {
  const docs = new Set(PARITY.resolution.docs);
  const concepts = new Set(PARITY.resolution.concepts);
  // Ingest adds no edge to a target already referenced or to the note itself,
  // with a concept's slug and concepts/<slug>.md counting as one target.
  const node = (name: string): string => {
    const slug = /^concepts\/([\s\S]*)\.md$/.exec(name)?.[1];
    return slug !== undefined && concepts.has(slug) ? slug : name;
  };

  it.each(PARITY.resolution.cases)("$name", ({ source, linked, body, edges }) => {
    const seen = new Set([source, ...linked].map(node));
    const out: string[] = [];
    for (const target of wikilinkTargets(body)) {
      const resolved = resolveWikilink(target, (d) => docs.has(d), (c) => concepts.has(c));
      if (resolved === null || resolved === "ambiguous" || seen.has(node(resolved.name))) continue;
      seen.add(node(resolved.name));
      out.push(resolved.name);
    }
    expect(out).toEqual(edges);
  });
});

describe("wikilink parsing is linear on a long line", () => {
  it.each([
    "[", "[[", "[[a|", "]", "`", "` ", "``` ", "\\", "\\`", "- ", "> ", " ", "#", "[[a]]", "x`y``",
  ])("%j", (piece) => {
    const line = piece.repeat(Math.floor(400_000 / piece.length));
    const start = Date.now();
    for (const body of [line, `${line}a`, `[[${line}`, `\`\`\`\n${line}`]) wikilinkTargets(body);
    expect(Date.now() - start).toBeLessThan(5000);
  }, 30000);
});

it("pairs backtick runs in linear time when many have no closer", () => {
  const n = 200_000;
  const body = `\`\`${" \`".repeat(n)} \`\`${" \\\`\` x".repeat(n)} [[a]]`;
  const start = Date.now();
  expect(wikilinkTargets(body)).toEqual(["a"]);
  expect(Date.now() - start).toBeLessThan(5000);
}, 120000);
