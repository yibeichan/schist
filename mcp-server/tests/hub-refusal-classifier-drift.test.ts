// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Drift guard for classifyPushFailure's hub vocabulary (#543).
 *
 * The classifier anchors on tokens the hub owns (REJECTED:, ERROR: timed out
 * diffing, the rate-limit line, schist-shell:). Every other classification
 * test hands it a string we wrote ourselves, so a reworded hub message or a
 * new rate limit would change real verdicts while the suite stayed green.
 * These tests read the vocabulary out of the Python producers
 * (cli/schist/pre_receive.py, rate_limit.py, hub_shell.py, acl.py) and
 * classify what those sources print.
 */
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { classifyPushFailure, formatPushFailure } from "../src/tools.js";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

const CLI_DIR = path.resolve(__dirname, "..", "..", "cli", "schist");
const readPy = (name: string): string => readFileSync(path.join(CLI_DIR, name), "utf-8");

const PRE_RECEIVE = readPy("pre_receive.py");
const RATE_LIMIT = readPy("rate_limit.py");
const HUB_SHELL = readPy("hub_shell.py");
const ACL = readPy("acl.py");

/** Run a Python f-string/str literal body through a placeholder fill. */
function fillPlaceholders(literal: string, value = "x"): string {
  return literal.replace(/\{[^{}]*\}/g, value);
}

/** Literal bodies of Python strings that start with the given prefix. */
function literalsStartingWith(source: string, prefix: string): string[] {
  // Comment lines are dropped: they quote hub strings in prose. The lookbehind
  // skips a quote that is escaped inside a longer literal.
  const code = source.split("\n").filter((l) => !l.trimStart().startsWith("#")).join("\n");
  const re = new RegExp('(?<![\\w\\\\])f?"(' + prefix + '(?:[^"\\\\]|\\\\.)*)"', "g");
  return [...code.matchAll(re)].map((m) => fillPlaceholders(m[1]));
}

/** What git prints around a hook refusal, with each hub line "remote:"-prefixed. */
function gitPushStderr(hubLines: string[], wrapper = true): string {
  const lines = hubLines.map((l) => "remote: " + l);
  if (wrapper) {
    lines.push(
      "To /srv/hub.git",
      " ! [remote rejected] main -> main (pre-receive hook declined)",
      "error: failed to push some refs to '/srv/hub.git'",
    );
  }
  return lines.join("\n");
}

const outcome = (stderr: string, code = 1) => ({ ok: false, code, stderr, stdout: "" });

describe("hub vocabulary drift guard (#543)", () => {
  // Positive controls: the extraction must actually find the strings it is
  // meant to guard, or every loop below is vacuously green.
  test("extraction finds the known producer literals", () => {
    const rejected = literalsStartingWith(PRE_RECEIVE, "REJECTED: ");
    // Exact counts on purpose: update them when a producer line is added or
    // removed, so a literal that stops matching the extraction cannot go unnoticed.
    expect(rejected).toHaveLength(10);
    expect(rejected.some((l) => l.includes("out-of-scope writes"))).toBe(true);
    expect(rejected.some((l) => l.includes("failed to load vault.yaml"))).toBe(true);
    const errors = literalsStartingWith(PRE_RECEIVE, "ERROR: ");
    expect(errors.some((l) => l.includes("timed out diffing"))).toBe(true);
    expect(literalsStartingWith(RATE_LIMIT, "REJECTED: rate limit exceeded")).toHaveLength(1);
    expect(literalsStartingWith(HUB_SHELL, "schist-shell: ")).toHaveLength(7);
  });

  test("every REJECTED line pre_receive.py prints classifies as acl-rejected, with or without git's wrapper", () => {
    const rejected = literalsStartingWith(PRE_RECEIVE, "REJECTED: ");
    for (const line of rejected) {
      for (const wrapper of [true, false]) {
        const verdict = classifyPushFailure(outcome(gitPushStderr([line], wrapper)));
        expect({ line, wrapper, verdict }).toEqual({ line, wrapper, verdict: "acl-rejected" });
      }
    }
  });

  test("every ERROR line pre_receive.py prints is transient, or named below as a known exception", () => {
    // A diff inspection failure is a hub error. Only a transient failure
    // qualifies for the transport grace period.
    const KNOWN_NOT_TRANSIENT = ["ERROR: failed to diff "];
    const errors = literalsStartingWith(PRE_RECEIVE, "ERROR: ");
    expect(errors).toHaveLength(6);
    const unclassified: string[] = [];
    for (const line of errors) {
      for (const wrapper of [true, false]) {
        const verdict = classifyPushFailure(outcome(gitPushStderr([line], wrapper)));
        if (verdict !== "transport" && !KNOWN_NOT_TRANSIENT.some((k) => line.startsWith(k))) {
          unclassified.push(line + " -> " + verdict);
        }
      }
    }
    expect(unclassified).toEqual([]);
  });

  test("the known non-transient ERROR line really is not transport (so the exception list stays honest)", () => {
    const verdict = classifyPushFailure(
      outcome(gitPushStderr(["ERROR: failed to diff aaa..bbb: boom"])),
    );
    expect(verdict).toBe("other");
  });

  test("every rate-limit reason the hub emits classifies as rate-limited", () => {
    const reasons = [...RATE_LIMIT.matchAll(/\breason="(\w+)"/g)]
      .map((m) => m[1])
      .filter((r) => r !== "ok" && r !== "db_unavailable");
    expect(new Set(reasons)).toEqual(new Set(["git_syncs_per_hour", "notes_per_sync"]));

    const template = RATE_LIMIT.match(/f"(REJECTED: rate limit exceeded \(\{reason\}[^"]*)"/);
    expect(template).not.toBeNull();
    for (const reason of reasons) {
      const line = template![1]
        .replace("{reason}", reason)
        .replace("{observed}", "21")
        .replace("{limit}", "20");
      const verdict = classifyPushFailure(
        outcome(gitPushStderr([line, "Identity: alpha"])),
      );
      expect({ reason, verdict }).toEqual({ reason, verdict: "rate-limited" });
    }
  });

  test("every DEFAULT_RATE_LIMITS key is either enforced by the hub hook or named below", () => {
    // A new limit the hub starts enforcing but the classifier does not know
    // would be reported as "ACL violation" (non-retriable). mcp_writes_per_hour
    // is a limit field the hub hook never emits (rate_limit.py has no such
    // reason), so it is listed here; adding any other key forces a decision.
    const block = ACL.match(/DEFAULT_RATE_LIMITS = \{([^}]*)\}/);
    expect(block).not.toBeNull();
    const keys = [...block![1].matchAll(/"(\w+)"\s*:/g)].map((m) => m[1]);
    expect(keys).toHaveLength(3);
    const NOT_EMITTED_BY_HUB_HOOK = new Set(["mcp_writes_per_hour"]);
    for (const key of keys) {
      if (NOT_EMITTED_BY_HUB_HOOK.has(key)) {
        expect(RATE_LIMIT).not.toMatch(new RegExp('reason="' + key + '"'));
        continue;
      }
      const verdict = classifyPushFailure(
        outcome(gitPushStderr(["REJECTED: rate limit exceeded (" + key + ": 11/10)"])),
      );
      expect({ key, verdict }).toEqual({ key, verdict: "rate-limited" });
    }
  });

  test("the hub's Retry after line, built from the producer's template, survives the sentinel's truncation", () => {
    // RETRY_WINDOW_RE is not exported, so observe it through the sentinel
    // detail: tailOutput lifts exactly this anchored line out of long output.
    const m = RATE_LIMIT.match(/f"(Retry after: \{retry_after\} seconds)/);
    expect(m).not.toBeNull();
    const retryLine = fillPlaceholders(m![1], "30");
    const filler = Array.from({ length: 30 }, (_, i) => "remote: filler line " + i + " " + "x".repeat(30));
    const sentinel = (producerLine: string) =>
      formatPushFailure(
        outcome(
          gitPushStderr([
            "REJECTED: rate limit exceeded (git_syncs_per_hour: 11/10)",
            "Identity: alpha",
            producerLine,
            ...filler,
          ]).replace(/^remote: remote: /gm, "remote: ")
        ),
      );
    expect(sentinel(retryLine)).toContain("remote: Retry after: 30 seconds");
    // Control: a line the classifier does not own is not lifted.
    expect(sentinel("Retry in: 30 seconds")).not.toContain("Retry in: 30 seconds");
  });

  test("every schist-shell refusal classifies as acl-rejected; the exec failure does not", () => {
    const lines = literalsStartingWith(HUB_SHELL, "schist-shell: ");
    const tail = "fatal: Could not read from remote repository.";
    let refusals = 0;
    for (const line of lines) {
      if (!/^schist-shell: [a-z]/.test(line)) continue; // the usage line is not a refusal
      const verdict = classifyPushFailure(outcome(line + "\n" + tail, 128));
      if (line.startsWith("schist-shell: failed to exec ")) {
        expect({ line, verdict }).not.toEqual({ line, verdict: "acl-rejected" });
      } else {
        refusals++;
        expect({ line, verdict }).toEqual({ line, verdict: "acl-rejected" });
      }
    }
    expect(refusals).toBe(6);
  });
});