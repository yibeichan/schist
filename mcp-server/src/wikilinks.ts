// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Body wikilinks, read and resolved as ingest does (cli/schist/ingest.py
 * wikilink_targets and resolve_wikilink; schema/SCHEMA.md, "Wikilinks").
 * schema/wikilink-parity.json holds the cases both languages pass. Every
 * pattern and loop here is linear in the input.
 */

import { trimConnectionWs } from "./markdown-parser.js";

const WIKILINK_RE = /\[\[([^\[\]|\n]+)(\|[^\[\]\n]*)?\]\]/g;
const LIST_ITEM = "(?:[-+*]|[0-9]{1,9}[.)])";
const CODE_FENCE_RE = new RegExp(`^(?:[ \\t>]|${LIST_ITEM}[ \\t])*(\`\`\`+|~~~+)`);
const OWN_BLOCK_RE = /^[ \t>]*(?:#{1,6}(?:[ \t]|$)|\|)/;
const LIST_ITEM_RE = new RegExp(`^[ \\t>]*${LIST_ITEM}(?:[ \\t]|$)`);
const BLANK_RE = /^[ \t>]*$/;

/** True when an odd number of backslashes precedes text[i]. */
function escaped(text: string, i: number): boolean {
  let j = i;
  while (j > 0 && text[j - 1] === "\\") j--;
  return (i - j) % 2 === 1;
}

/** Replace each inline code span with a NUL. A backtick run closes at the
 * next run of the same length; a run with no partner is literal text. */
function blankCodeSpans(text: string): string {
  const runs = Array.from(text.matchAll(/`+/g), (m) => [m.index, m.index + m[0].length]);
  const sameLength = new Map<number, number[]>();
  runs.forEach(([start, end], index) => {
    const list = sameLength.get(end - start);
    if (list) list.push(index);
    else sameLength.set(end - start, [index]);
  });
  const seen = new Map<number, number>();
  const out: string[] = [];
  let pos = 0;
  let i = 0;
  while (i < runs.length) {
    let [start] = runs[i];
    const end = runs[i][1];
    if (escaped(text, start)) start++; // a backslash makes the first backtick literal
    const candidates = sameLength.get(end - start) ?? [];
    let k = seen.get(end - start) ?? 0;
    while (k < candidates.length && candidates[k] <= i) k++;
    // Kept even without a closer, so no later run passes these again.
    seen.set(end - start, k);
    if (k === candidates.length) {
      i++;
    } else {
      i = candidates[k];
      out.push(text.slice(pos, start), "\0");
      pos = runs[i][1];
      i++;
    }
  }
  out.push(text.slice(pos));
  return out.join("");
}

/** The body without fenced code, in the blocks an inline code span cannot
 * cross: paragraphs, list items, headings, and table rows. */
function* textBlocks(body: string): Generator<string> {
  let block: string[] = [];
  let fence = "";
  for (const line of body.split("\n")) {
    if (fence) {
      let a = 0;
      let b = line.length;
      while (a < b && " \t>".includes(line[a])) a++;
      while (b > a && " \t".includes(line[b - 1])) b--;
      const rest = line.slice(a, b);
      if (rest.startsWith(fence) && [...rest].every((c) => c === fence[0])) fence = "";
      continue;
    }
    const opener = CODE_FENCE_RE.exec(line);
    if (opener && !(opener[1][0] === "`" && line.includes("`", opener[0].length))) fence = opener[1];
    const blank = BLANK_RE.test(line);
    const own = OWN_BLOCK_RE.test(line);
    if (block.length > 0 && (fence || blank || own || LIST_ITEM_RE.test(line))) {
      yield block.join("\n");
      block = [];
    }
    if (fence || blank) continue;
    if (own) yield line;
    else block.push(line);
  }
  if (block.length > 0) yield block.join("\n");
}

/** The targets of `[[target]]` and `[[target|label]]` outside code, in order,
 * for a body as connectionBody() returns it. */
export function wikilinkTargets(body: string): string[] {
  const targets: string[] = [];
  for (const block of textBlocks(body)) {
    const text = blankCodeSpans(block);
    for (const m of text.matchAll(WIKILINK_RE)) {
      if (escaped(text, m.index)) continue;
      let target = m[1];
      if (m[2] && target.endsWith("\\")) target = target.slice(0, -1); // `[[a\|b]]` in a table cell
      target = trimConnectionWs(target);
      if (target) targets.push(target);
    }
  }
  return targets;
}

/** The names `target` is read as, in order: itself, then without a `#heading`. */
export function wikilinkCandidates(target: string): string[] {
  const hash = target.indexOf("#");
  return hash !== -1 && hash < target.length - 1
    ? [target, trimConnectionWs(target.slice(0, hash))]
    : [target];
}

/**
 * The document id or concept slug `target` names; null when it names none;
 * "ambiguous" when it could name either of two (ingest adds no edge then).
 */
export function resolveWikilink(
  target: string,
  hasDoc: (id: string) => boolean,
  hasConcept: (slug: string) => boolean,
): { name: string } | "ambiguous" | null {
  for (const candidate of wikilinkCandidates(target)) {
    if (hasDoc(candidate) || hasConcept(candidate)) return { name: candidate };
    const lower = candidate.toLowerCase();
    const named = hasConcept(lower) ? [lower] : [];
    // A document id written without `.md`. `#part` alone points into the note
    // it is in, not at a file '#part.md'.
    if (!candidate.startsWith("#") && hasDoc(`${candidate}.md`)) named.push(`${candidate}.md`);
    if (named.length > 1) return "ambiguous";
    if (named.length === 1) return { name: named[0] };
  }
  return null;
}
