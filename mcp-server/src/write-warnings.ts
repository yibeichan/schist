// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * The non-blocking `warnings` of create_note and update_note: links that
 * will not connect the note just written. The write has already happened, so
 * nothing here refuses it or throws.
 *
 * Index lookups are by primary key, and the file lookups that cover a file
 * the index does not hold yet have a fixed limit, so neither the size of the
 * vault nor the number of links adds file-system calls without bound. A note
 * or concept outside the caller's vault.yaml read grants is treated exactly as
 * one that does not exist.
 */

import * as fs from "fs/promises";
import * as path from "path";
import { connectionBody, scanNoteConnections, parseNote, connectionsProblemOf } from "./markdown-parser.js";
import { wikilinkTargets, wikilinkCandidates, resolveWikilink } from "./wikilinks.js";
import { withIndexLookup, type IndexLookup } from "./sqlite-reader.js";
import { loadVaultAcl, resolveAclIdentity, scopeMatches, deriveScope } from "./vault-acl.js";
import { isConceptDirName, noteIdShapeError } from "./note-id.js";

const MAX_WARNINGS = 10;
const MAX_ECHO_CHARS = 80;
/** Distinct targets looked up in the index for one write. */
const MAX_TARGETS = 1000;
/** lstat and readdir calls for one write. */
export const MAX_FILE_CALLS = 100;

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

/** The file-system calls the checks make. */
export interface FileSystem {
  lstat(file: string): Promise<unknown>;
  readdir(dir: string): Promise<{ name: string; isFile(): boolean; isDirectory(): boolean }[]>;
}

const DISK: FileSystem = {
  lstat: (file) => fs.lstat(file),
  readdir: (dir) => fs.readdir(dir, { withFileTypes: true }),
};

/**
 * Whether `rel` names a regular file, spelled as its directory entries are and
 * reached through no symlink; null once MAX_FILE_CALLS are spent. A
 * case-insensitive file system answers lstat for any spelling, so the names
 * are compared with the listings. An absent file costs one call.
 */
function fileLookup(vaultRoot: string, files: FileSystem): (rel: string) => Promise<boolean | null> {
  let calls = 0;
  const listings = new Map<string, Awaited<ReturnType<FileSystem["readdir"]>>>();
  return async (rel) => {
    try {
      if (calls >= MAX_FILE_CALLS) return null;
      calls++;
      await files.lstat(path.join(vaultRoot, rel));
      const names = rel.split("/");
      let dir = vaultRoot;
      for (const [i, name] of names.entries()) {
        let listing = listings.get(dir);
        if (listing === undefined) {
          if (calls >= MAX_FILE_CALLS) return null;
          calls++;
          listing = await files.readdir(dir);
          listings.set(dir, listing);
        }
        const entry = listing.find((e) => e.name === name);
        if (!entry || !(i === names.length - 1 ? entry.isFile() : entry.isDirectory())) return false;
        dir = path.join(dir, name);
      }
      return true;
    } catch {
      return false;
    }
  };
}

/** A link or slug the index does not settle. */
interface Unsettled {
  /** Files that would settle it. */
  paths: string[];
  /** The warning, or null when the files in `onDisk` settle it. */
  check(onDisk: ReadonlySet<string>): string | null;
}

export async function writeWarnings(args: {
  vaultRoot: string;
  directories: readonly string[];
  owner: string;
  /** Vault-relative id of the note just written, and its text. */
  id: string;
  content: string;
  normalizeSlug: (value: string) => string;
  files?: FileSystem;
}): Promise<string[]> {
  const { vaultRoot, id, content, normalizeSlug } = args;
  const warnings: string[] = [];
  const unlinked =
    "no concepts, no ## Connections entries, and no wikilink that resolves: " +
    "add an existing slug to concepts, or a link to a related note";
  try {
    const isConceptNote = isConceptDirName(id.split("/")[0]);
    const { scan } = scanNoteConnections(content);
    const rawConcepts: unknown = parseNote(content).metadata.concepts;
    const concepts = isConceptNote ? [] : [...new Set(
      (Array.isArray(rawConcepts) ? rawConcepts : [])
        .filter((c): c is string => typeof c === "string")
        .map(normalizeSlug)
        .filter((c) => c !== ""),
    )];
    const connectionTargets = [...new Set(scan.edges.map((e) => e.connection.target))];
    const listed = new Set(connectionTargets);
    const linkTargets = [...new Set(wikilinkTargets(connectionBody(content)))].filter((t) => !listed.has(t));
    // A concept node has neither field, and a section the connection rule
    // cannot read is already reported by connectionsWarning.
    const mayBeUnlinked = !isConceptNote && concepts.length === 0 && connectionTargets.length === 0 &&
      connectionsProblemOf(scan) === null;
    // Without wikilinks there is nothing to look up before saying so.
    if (mayBeUnlinked && linkTargets.length === 0) return [unlinked];
    if (concepts.length + connectionTargets.length + linkTargets.length === 0) return [];
    if (connectionTargets.length + linkTargets.length > MAX_TARGETS) {
      console.error(`[schist] link warnings: only the first ${MAX_TARGETS} targets of ${quote(id)} are checked`);
    }
    const connections = connectionTargets.slice(0, MAX_TARGETS);
    const links = linkTargets.slice(0, MAX_TARGETS - connections.length);

    const acl = loadVaultAcl(vaultRoot);
    const grants = acl === null ? ["*"] : acl.access[resolveAclIdentity(args.owner)]?.read ?? [];
    const visible = (rel: string): boolean => scopeMatches(grants, deriveScope(rel));
    // The index does not say which note put a concept in it, so under a
    // limited grant only a concept file the caller can read counts.
    const readsAll = grants.includes("*");

    await withIndexLookup(vaultRoot, async (index: IndexLookup) => {
      const conceptFiles = (slug: string): string[] =>
        slug !== normalizeSlug(slug) || slug.includes("/")
          ? []
          : ["concepts", "Concepts"].map((dir) => `${dir}/${slug}.md`).filter(visible);
      /** Whether ingest would index a file at `rel` that the caller may read. */
      const mayBeNote = (rel: string): boolean =>
        noteIdShapeError(rel) === null && path.posix.normalize(rel) === rel &&
        path.posix.basename(rel).toLowerCase() !== "readme.md" &&
        (isConceptDirName(rel.split("/")[0]) || args.directories.includes(rel.split("/")[0])) &&
        visible(rel);
      let onDisk: ReadonlySet<string> = new Set();
      const hasDoc = (doc: string): boolean =>
        doc === id || onDisk.has(doc) || (visible(doc) && index.hasDoc(doc));
      const hasConcept = (slug: string): boolean =>
        slug === normalizeSlug(slug) &&
        ((readsAll && index.concept(slug) !== null) || conceptFiles(slug).some(hasDoc));
      /** What a `## Connections` target connects to: ingest stores it as
       * written, so only an exact id, slug, or concepts/<slug>.md does. */
      const connects = (target: string): boolean =>
        hasDoc(target) || hasConcept(target) ||
        (/^concepts\/[^/]+\.md$/.test(target) && hasConcept(target.slice("concepts/".length, -3)));

      let connected = false;
      const unsettled: Unsettled[] = [];
      /** Settle what the index can; keep the rest, in the order reported. */
      const add = (item: Unsettled): void => {
        if (item.check(new Set()) !== null) unsettled.push(item);
      };
      index.snapshot(() => {
        for (const slug of concepts) {
          add({
            paths: conceptFiles(slug),
            check: (disk) => {
              onDisk = disk;
              // A concept the index describes has a file under another name.
              return conceptFiles(slug).some(hasDoc) || (readsAll && index.concept(slug)?.described)
                ? null
                : `concept ${quote(slug)} has no concept file: create it with create_concept`;
            },
          });
        }
        for (const target of connections) {
          add({
            paths: [target, ...conceptFiles(target)],
            check: (disk) => {
              onDisk = disk;
              // `id` without `.md` is still a link to this note.
              if (connects(target) || `${target}.md` === id) return null;
              const lower = target.toLowerCase();
              const existing = [
                lower,
                `${target}.md`,
                lower.replace(/^concepts\/(.*)\.md$/, "concepts/$1.md"),
              ].find((name) => name !== target && connects(name));
              return `connection target ${quote(target)} matches no note or concept: ` +
                (existing !== undefined ? `write ${quote(existing)}` : "use a note id or concept slug");
            },
          });
        }
        for (const target of links) {
          // `[[#heading]]` points into this note: never reported, and no file
          // is looked up for it.
          const own = target.startsWith("#");
          if (own && !mayBeUnlinked) continue;
          const check = (disk: ReadonlySet<string>): string | null => {
            onDisk = disk;
            const resolved = resolveWikilink(target, hasDoc, hasConcept);
            if (resolved === "ambiguous") {
              return `wikilink ${quote(target)} names both a concept and a note: write the exact slug or note id`;
            }
            if (resolved !== null) {
              if (resolved.name !== id) connected = true;
              return null;
            }
            return own ? null : `wikilink ${quote(target)} matches no note or concept: use a note id or concept slug`;
          };
          add({
            paths: wikilinkCandidates(target).flatMap((c) =>
              [c, `${c}.md`, ...conceptFiles(c), ...conceptFiles(c.toLowerCase())]),
            check,
          });
        }
      });

      // The index can lag a file just written: look for the files of what is
      // left, only as far as it would be reported.
      const lookup = fileLookup(vaultRoot, args.files ?? DISK);
      let complete = true;
      for (const item of unsettled) {
        if (warnings.length > MAX_WARNINGS) break;
        const found = new Set<string>();
        for (const rel of new Set(item.paths.filter(mayBeNote))) {
          const exists = await lookup(rel);
          if (exists === null) complete = false;
          else if (exists) found.add(rel);
        }
        if (!complete) {
          console.error(`[schist] link warnings: file lookup limit reached for ${quote(id)}; some links are unchecked`);
          break;
        }
        const warning = item.check(found);
        if (warning !== null) warnings.push(warning);
      }
      if (mayBeUnlinked && !connected && complete) warnings.unshift(unlinked);
    });
    if (warnings.length > MAX_WARNINGS) {
      warnings.splice(MAX_WARNINGS, Infinity, "more warnings not shown: fix these, then update the note to check again");
    }
  } catch (e) {
    console.error(`[schist] link warnings skipped: ${e instanceof Error ? e.message : String(e)}`);
  }
  return warnings;
}
