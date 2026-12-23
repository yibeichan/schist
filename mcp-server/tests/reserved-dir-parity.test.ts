// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * MCP's inReservedDir and the CLI's ingest.in_skipped_dir must agree on which
 * resolved paths lie in git's or schist's own directory.
 * schema/reserved-dir-parity.json is consumed here and by
 * cli/tests/test_ingest.py.
 */
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { inReservedDir } from "../src/git-writer.js";

const here = path.dirname(fileURLToPath(import.meta.url));
const cases = JSON.parse(
  readFileSync(path.resolve(here, "..", "..", "schema", "reserved-dir-parity.json"), "utf-8"),
) as { path: string; reserved: boolean }[];

describe("reserved directory parity", () => {
  test.each(cases)("$path", (c) => {
    expect(inReservedDir("/vault", path.join("/vault", c.path))).toBe(c.reserved);
  });
});
