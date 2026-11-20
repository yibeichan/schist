// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Runs in every jest worker before a test file loads (jest "setupFiles").
 *
 * Write tools call triggerIngestion(), which spawns `schist-ingest` without
 * awaiting it. A suite that makes a successful write and then deletes its temp
 * vault can lose that race: the ingester writes into .schist/ while fs.rm is
 * emptying it and cleanup fails with ENOTEMPTY (#773).
 *
 * Pin the ingester to `true` for every suite so background ingestion does
 * nothing. A suite that needs the real ingester sets SCHIST_INGEST_BIN itself
 * (see local-ingest-bin.ts); that assignment happens after this file and wins.
 * The value is set unconditionally: an operator's SCHIST_INGEST_BIN exported
 * in the shell would otherwise bring the race back.
 */
process.env.SCHIST_INGEST_BIN = "true";
