// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { afterAll, afterEach, beforeEach, describe, expect, jest, test } from "@jest/globals";
import { maybeSpokePull } from "../src/tools.js";
import { cleanupCreatedDirs, installStub, makeSpokeVault, readLines } from "./spoke-sync-stub.js";

afterAll(cleanupCreatedDirs);

describe("maybeSpokePull when the vault write lock is busy (#739)", () => {
  let errSpy: ReturnType<typeof jest.spyOn>;
  beforeEach(() => {
    errSpy = jest.spyOn(console, "error").mockImplementation(() => {});
  });
  afterEach(() => {
    errSpy.mockRestore();
  });

  test("exit 75 ends the pull silently: one attempt, no retry, no warning, no throw", async () => {
    const vault = await makeSpokeVault();
    const stub = await installStub(vault, 'echo "TIMEOUT holder=test-writer" >&2\nexit 75');
    try {
      const t0 = Date.now();
      await expect(maybeSpokePull(vault, 20_000)).resolves.toBeUndefined();
      // Returned on the child's exit, not on the cap.
      expect(Date.now() - t0).toBeLessThan(15_000);
      expect(await readLines(stub.log)).toEqual([`--vault ${vault} sync pull --lock-timeout 1`]);
      expect(errSpy).not.toHaveBeenCalled();
    } finally {
      await stub.restore();
    }
  }, 60_000);

  test("exit 75 is not mistaken for the old-CLI usage error, even if stderr names the flag", async () => {
    // Only exit code 2 with an "unrecognized arguments" line selects the plain
    // retry. A busy lock must not trigger a second pull that waits on it again.
    const vault = await makeSpokeVault();
    const stub = await installStub(vault, 'echo "unrecognized arguments: --lock-timeout" >&2\nexit 75');
    try {
      await maybeSpokePull(vault, 20_000);
      expect(await readLines(stub.log)).toEqual([`--vault ${vault} sync pull --lock-timeout 1`]);
    } finally {
      await stub.restore();
    }
  }, 60_000);
});
