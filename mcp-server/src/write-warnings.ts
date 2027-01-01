// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * The non-blocking `warnings` of create_note and update_note: links that
 * will not connect the note just written. The write has already happened, so
 * nothing here refuses it or throws.
 *
 * Every lookup is by primary key or by path, so the cost does not grow with
 * the vault. A note or concept outside the caller's vault.yaml read grants is
 * treated exactly as one that does not exist.
 */

import * as fs from "fs";
import * as path from "path";
import { connectionBody, scanNoteConnections, parseNote, connectionsProblemOf } from "./markdown-parser.js";
import { wikilinkTargets, resolveWikilink } from "./wikilinks.js";
import { withIndexLookup, type IndexLookup } from "./sqlite-reader.js";
import { loadVaultAcl, resolveAclIdentity, scopeMatches, deriveScope } from "./vault-acl.js";
import { isConceptDirName, noteIdShapeError } from "./note-id.js";

const MAX_WARNINGS = 10;
const MAX_ECHO_CHARS = 80;

/** Note text as a quoted, single-line, bounded string: control, format, and
 * line separator characters are escaped, so it cannot pose as other output. */
function quote(value: string): string {
  const chars = Array.from(value.slice(0, MAX_ECHO_CHARS * 2));
  const cut = chars.length > MAX_ECHO_CHARS || value.length > MAX_ECHO_CHARS * 2;
  return JSON.stringify(chars.slice(0, MAX_ECHO_CHARS).join("") + (cut ? "…" : "")).replace(
    /[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/gu,
    (c) => `\\u{${c.codePointAt(0)!.toString(16)}}`,
  );
}

/** Whether `rel` is a regular file reached through no symlink. */
function isPlainFile(vaultRoot: string, rel: string): boolean {
  try {
    const real = fs.realpathSync(path.join(vaultRoot, rel));
    return real === path.join(fs.realpathSync(vaultRoot), rel) && fs.statSync(real).isFile();
  } catch {
    return false;
  }
}

export function writeWarnings(args: {
  vaultRoot: string;
  directories: readonly string[];
  owner: string;
  /** Vault-relative id of the note just written, and its text. */
  id: string;
  content: string;
  normalizeSlug: (value: string) => string;
}): string[] {
  const { vaultRoot, id, content, normalizeSlug } = args;
  const warnings: string[] = [];
  try {
    const isConceptNote = isConceptDirName(id.split("/")[0]);
    const { scan } = scanNoteConnections(content);
    const rawConcepts: unknown = parseNote(content).metadata.concepts;
    const concepts = [...new Set(
      (Array.isArray(rawConcepts) ? rawConcepts : [])
        .filter((c): c is string => typeof c === "string")
        .map(normalizeSlug)
        .filter((c) => c !== ""),
    )];
    // A concept node has neither field, and a section the connection rule
    // cannot read is already reported by connectionsWarning.
    if (!isConceptNote && concepts.length === 0 && scan.edges.length === 0 &&
        connectionsProblemOf(scan) === null) {
      warnings.push(
        "no concepts and no ## Connections entries: add an existing slug to concepts, " +
        "or a connection to a related note",
      );
    }
    const connectionTargets = [...new Set(scan.edges.map((e) => e.connection.target))];
    const linkTargets = [...new Set(wikilinkTargets(connectionBody(content)))];
    if ((isConceptNote || concepts.length === 0) && connectionTargets.length === 0 && linkTargets.length === 0) {
      return warnings;
    }

    const acl = loadVaultAcl(vaultRoot);
    const grants = acl?.access[resolveAclIdentity(args.owner)]?.read;
    const visible = (rel: string): boolean => acl === null || scopeMatches(grants ?? [], deriveScope(rel));

    const more = withIndexLookup(vaultRoot, (index: IndexLookup) => {
      const hasDoc = (doc: string): boolean =>
        doc === id ||
        (visible(doc) &&
          (index.hasDoc(doc) ||
            // The index can lag a file just written.
            (noteIdShapeError(doc) === null && args.directories.includes(doc.split("/")[0]) &&
              isPlainFile(vaultRoot, doc))));
      const conceptFiles = (slug: string): string[] =>
        slug.includes("/") ? [] : ["concepts", "Concepts"]
          .map((dir) => `${dir}/${slug}.md`)
          .filter((rel) => noteIdShapeError(rel) === null && visible(rel));
      const hasConceptFile = (slug: string): boolean =>
        conceptFiles(slug).some((rel) => hasDoc(rel) || isPlainFile(vaultRoot, rel));
      const seesConcepts = visible("concepts/x.md") || visible("Concepts/x.md");
      const hasConcept = (slug: string): boolean =>
        slug === normalizeSlug(slug) &&
        ((seesConcepts && index.concept(slug) !== null) || hasConceptFile(slug));
      /** What a `## Connections` target connects to: ingest stores it as
       * written, so only an exact id, slug, or concepts/<slug>.md does. */
      const connects = (target: string): boolean =>
        hasDoc(target) || hasConcept(target) ||
        (/^concepts\/[^/]+\.md$/.test(target) && hasConcept(target.slice("concepts/".length, -3)));

      const found = function* (): Generator<string> {
        for (const slug of isConceptNote ? [] : concepts) {
          // A concept the index describes has a file under another name.
          if (hasConceptFile(slug) || (seesConcepts && index.concept(slug)?.described)) continue;
          yield `concept ${quote(slug)} has no concept file: create it with create_concept`;
        }
        for (const target of connectionTargets) {
          // `id` without `.md` is still a link to this note.
          if (connects(target) || `${target}.md` === id) continue;
          const lower = target.toLowerCase();
          const existing = [
            lower,
            `${target}.md`,
            lower.replace(/^concepts\/(.*)\.md$/, "concepts/$1.md"),
          ].find((name) => name !== target && connects(name));
          yield `connection target ${quote(target)} matches no note or concept: ` +
            (existing !== undefined ? `write ${quote(existing)}` : "use a note id or concept slug");
        }
        const reported = new Set(connectionTargets);
        for (const target of linkTargets) {
          if (reported.has(target)) continue;
          const resolved = resolveWikilink(target, hasDoc, hasConcept);
          if (resolved === "ambiguous") {
            yield `wikilink ${quote(target)} names both a concept and a note: write the exact slug or note id`;
          } else if (resolved === null && !target.startsWith("#")) {
            // `[[#heading]]` points into this note.
            yield `wikilink ${quote(target)} matches no note or concept: use a note id or concept slug`;
          }
        }
      };
      for (const warning of found()) {
        if (warnings.length === MAX_WARNINGS) return true;
        warnings.push(warning);
      }
      return false;
    });
    if (more) warnings.push("more warnings not shown: fix these, then update the note to check again");
  } catch (e) {
    console.error(`[schist] link warnings skipped: ${e instanceof Error ? e.message : String(e)}`);
  }
  return warnings;
}
