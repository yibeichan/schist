// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * The jest run pins SCHIST_INGEST_BIN to a no-op (tests/setup-ingest-stub.cjs)
 * so a write tool's un-awaited `schist-ingest` cannot write into a temp vault
 * while a suite is deleting it (#780). A suite that needs the real ingester
 * sets the variable itself (see local-ingest-bin.ts).
 */
describe("default ingest stub (#780)", () => {
  test("SCHIST_INGEST_BIN is the no-op for a suite that sets nothing", () => {
    expect(process.env.SCHIST_INGEST_BIN).toBe("true");
  });
});
