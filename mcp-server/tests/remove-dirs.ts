// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import * as fs from "fs/promises";

/**
 * Remove a suite's temporary directories. Every directory is attempted even
 * when one removal fails, so a single failure does not leave the rest behind;
 * the first failure is then thrown. `maxRetries` retries transient errors such
 * as ENOTEMPTY.
 */
export async function removeDirs(dirs: Iterable<string>): Promise<void> {
  const results = await Promise.allSettled(
    Array.from(dirs, (dir) => fs.rm(dir, { recursive: true, force: true, maxRetries: 3 })),
  );
  const failed = results.find((r) => r.status === "rejected");
  if (failed) throw failed.reason;
}
