// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { jest } from "@jest/globals";
import * as fs from "fs";
import * as os from "os";
import * as path from "path";
import { fileURLToPath } from "url";
import { withVaultLock, helperWaitedOnLock, VaultLockTimeout, VaultLockFailed, _resetVaultLockWarningForTests } from "../src/vault-lock.js";
import { localSchistWrapperScript, spawnHolder, tryLock } from "./local-schist-bin.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, "..", "..");
let tmp: string;
let vault: string;
let wrapper: string;
const prevBin = process.env.SCHIST_LOCK_BIN;

function writeScript(name: string, body: string): string {
  const p = path.join(tmp, name);
  fs.writeFileSync(p, body, { mode: 0o755 });
  return p;
}

beforeAll(() => {
  tmp = fs.mkdtempSync(path.join(os.tmpdir(), "vault-lock-"));
  vault = path.join(tmp, "vault");
  fs.mkdirSync(path.join(vault, ".schist"), { recursive: true });
  wrapper = writeScript("schist", localSchistWrapperScript(repoRoot));
  process.env.SCHIST_LOCK_BIN = wrapper;
});

afterAll(() => {
  if (prevBin === undefined) delete process.env.SCHIST_LOCK_BIN;
  else process.env.SCHIST_LOCK_BIN = prevBin;
  fs.rmSync(tmp, { recursive: true, force: true });
});

// A process that was killed but not yet reaped still answers kill(pid, 0). In
// a container whose PID 1 does not reap orphans, a group-killed background
// child stays a zombie for good, so liveness reads the state from /proc (#741).
// /proc is Linux-specific: elsewhere the read fails and this reports "running".
function isRunning(pid: number): boolean {
  // Only ESRCH means no such process; EPERM means it exists.
  try { process.kill(pid, 0); } catch (e) { if ((e as NodeJS.ErrnoException).code === "ESRCH") return false; }
  try {
    const stat = fs.readFileSync(`/proc/${pid}/stat`, "utf-8");
    return stat.slice(stat.lastIndexOf(")") + 2, stat.lastIndexOf(")") + 3) !== "Z";
  } catch { return true; }
}

const probe = () => tryLock(wrapper, vault, 0.2);

test("holds the flock for the span of fn and releases after", async () => {
  await withVaultLock(vault, 5000, async (h) => {
    expect(h.crossProcess).toBe(true);
    expect(await probe()).toBe(75);
  });
  expect(await probe()).toBe(0);
}, 30000);

test("releases when fn throws", async () => {
  await expect(withVaultLock(vault, 5000, async () => { throw new Error("boom"); })).rejects.toThrow("boom");
  expect(await probe()).toBe(0);
}, 30000);

test("timeout names the holder", async () => {
  const holder = await spawnHolder(wrapper, vault);
  try {
    const err = await withVaultLock(vault, 500, async () => {}).catch((e) => e);
    expect(err).toBeInstanceOf(VaultLockTimeout);
    expect(err.message).toMatch(/^vault write lock busy \(held by .+\)$/);
    expect(err.holder).not.toBe("unknown");
  } finally {
    const closed = new Promise((r) => holder.once("close", r));
    holder.stdin.end();
    await closed;
  }
}, 30000);

// The backstop (#742) fires when the helper neither takes the lock nor exits.
// What it reports depends on what the helper said, not on how long it took.
async function backstop(script: string): Promise<{ err: any; ms: number }> {
  const prev = process.env.SCHIST_LOCK_BIN;
  process.env.SCHIST_LOCK_BIN = script;
  try {
    const t0 = Date.now();
    const err = await withVaultLock(vault, 100, async () => {}).catch((e) => e);
    return { err, ms: Date.now() - t0 };
  } finally { process.env.SCHIST_LOCK_BIN = prev; }
}

test("acquire backstop: a helper that printed STARTED is waiting on a busy lock, holder unknown", async () => {
  const waiting = writeScript("waiting", "#!/bin/sh\necho STARTED\nexec sleep 60\n");
  const { err, ms } = await backstop(waiting);
  expect(err).toBeInstanceOf(VaultLockTimeout);
  expect(err.holder).toBe("unknown");
  expect(err.reported).toBe(true);
  expect(err.message).toBe("vault write lock busy (held by unknown)");
  expect(ms).toBeLessThan(15000);
}, 30000);

test("acquire backstop: a helper that printed nothing is a retryable timeout that names no holder", async () => {
  // A slow start, or an older CLI whose helper never prints STARTED: the
  // cause is not known, so it must not read as a held lock or a dead helper.
  const wedged = writeScript("wedged", "#!/bin/sh\nexec sleep 60\n");
  const { err, ms } = await backstop(wedged);
  expect(err).toBeInstanceOf(VaultLockTimeout);
  expect(err).not.toBeInstanceOf(VaultLockFailed);
  expect(err.reported).toBe(false);
  expect(err.message).toMatch(/did not report in time/);
  expect(err.message).toMatch(/may be busy, or the helper slow to start/);
  expect(err.message).not.toMatch(/held by/);
  expect(ms).toBeLessThan(15000);
}, 30000);

test("helperWaitedOnLock: busy only when STARTED came at least half the timeout before the backstop (#964)", () => {
  expect(helperWaitedOnLock(null, 7000, 2000)).toBe(false); // no STARTED
  expect(helperWaitedOnLock(6500, 7000, 2000)).toBe(false); // waited 500 of 2000
  expect(helperWaitedOnLock(6001, 7000, 2000)).toBe(false); // just under half
  expect(helperWaitedOnLock(6000, 7000, 2000)).toBe(true); // exactly half
  expect(helperWaitedOnLock(0, 7000, 2000)).toBe(true);
  expect(helperWaitedOnLock(5, 5, 0)).toBe(true); // timeoutMs 0: any STARTED counts
  expect(helperWaitedOnLock(null, 5, 0)).toBe(false);
});

test("acquire backstop: STARTED printed just before the backstop is not reported as a busy lock (#964)", async () => {
  // The helper starts late (cold uv cache, slow mount) and prints STARTED a
  // moment before the backstop (timeout + 5 s) kills it. It has waited on the
  // flock for far less than its own timeout, so the lock is not known to be
  // busy and the error must not say it is.
  const late = writeScript("late-started", "#!/bin/sh\nsleep 6.5\necho STARTED\nexec sleep 60\n");
  const prev = process.env.SCHIST_LOCK_BIN;
  process.env.SCHIST_LOCK_BIN = late;
  try {
    const err = await withVaultLock(vault, 2000, async () => {}).catch((e) => e);
    expect(err).toBeInstanceOf(VaultLockTimeout);
    expect(err.reported).toBe(false);
    expect(err.message).toMatch(/did not report in time/);
    expect(err.message).not.toMatch(/held by/);
  } finally { process.env.SCHIST_LOCK_BIN = prev; }
}, 30000);

test("acquire backstop: STARTED printed well before the backstop is still a busy lock (#964)", async () => {
  // Waited most of its own timeout (STARTED at once, the backstop 5 s after
  // the timeout): the flock wait was real.
  const early = writeScript("early-started", "#!/bin/sh\necho STARTED\nexec sleep 60\n");
  const prev = process.env.SCHIST_LOCK_BIN;
  process.env.SCHIST_LOCK_BIN = early;
  try {
    const err = await withVaultLock(vault, 2000, async () => {}).catch((e) => e);
    expect(err).toBeInstanceOf(VaultLockTimeout);
    expect(err.reported).toBe(true);
    expect(err.message).toBe("vault write lock busy (held by unknown)");
  } finally { process.env.SCHIST_LOCK_BIN = prev; }
}, 30000);

test("acquire backstop: an old-style helper that prints only LOCKED still takes the lock", async () => {
  const old = writeScript("old-style", "#!/bin/sh\necho LOCKED\nexec cat >/dev/null\n");
  const prev = process.env.SCHIST_LOCK_BIN;
  process.env.SCHIST_LOCK_BIN = old;
  try {
    await withVaultLock(vault, 1000, async (h) => { expect(h.crossProcess).toBe(true); });
  } finally { process.env.SCHIST_LOCK_BIN = prev; }
}, 30000);

test("acquire: STARTED and LOCKED arriving in one chunk still take the lock", async () => {
  const both = writeScript("both", "#!/bin/sh\nprintf 'STARTED\\nLOCKED\\n'\nexec cat >/dev/null\n");
  const prev = process.env.SCHIST_LOCK_BIN;
  process.env.SCHIST_LOCK_BIN = both;
  try {
    await withVaultLock(vault, 1000, async (h) => { expect(h.crossProcess).toBe(true); });
  } finally { process.env.SCHIST_LOCK_BIN = prev; }
}, 30000);

test("a helper that printed STARTED and then exited without the lock is a failed helper", async () => {
  const dies = writeScript("dies", "#!/bin/sh\necho STARTED\necho 'OSError: [Errno 37] No locks available' >&2\nexit 1\n");
  const { err } = await backstop(dies);
  expect(err).toBeInstanceOf(VaultLockFailed);
  expect(err.message).toContain("No locks available");
}, 30000);

test("lost lock: assertStillHeld throws after the helper dies", async () => {
  await withVaultLock(vault, 5000, async (h) => {
    expect(() => h.assertStillHeld()).not.toThrow();
    (h as any)._child.kill("SIGKILL");
    await new Promise((r) => setTimeout(r, 300));
    expect(() => h.assertStillHeld()).toThrow(/vault write lock lost/);
    try { h.assertStillHeld(); } catch (e: any) { expect(e.error).toBe("GIT_ERROR"); }
  });
}, 30000);

test("_child is not enumerable", async () => {
  await withVaultLock(vault, 5000, async (h) => {
    expect(Object.keys(h)).not.toContain("_child");
  });
}, 30000);

test("fallback when the CLI is missing: runs fn, warns once", async () => {
  _resetVaultLockWarningForTests();
  const prev = process.env.SCHIST_LOCK_BIN;
  process.env.SCHIST_LOCK_BIN = "/nonexistent/schist";
  const err = jest.spyOn(console, "error").mockImplementation(() => {});
  try {
    for (let i = 0; i < 2; i++) await withVaultLock(vault, 1000, async (h) => { expect(h.crossProcess).toBe(false); h.assertStillHeld(); });
    expect(err.mock.calls.filter((c) => String(c[0]).includes("cross-process vault lock unavailable")).length).toBe(1);
  } finally { process.env.SCHIST_LOCK_BIN = prev; err.mockRestore(); }
});

test("fallback when the CLI predates `lock` (usage error exit 2)", async () => {
  _resetVaultLockWarningForTests();
  const old = writeScript("old-schist", "#!/bin/sh\necho \"schist: error: argument command: invalid choice: 'lock'\" >&2; exit 2\n");
  const prev = process.env.SCHIST_LOCK_BIN;
  process.env.SCHIST_LOCK_BIN = old;
  const err = jest.spyOn(console, "error").mockImplementation(() => {});
  try {
    await withVaultLock(vault, 1000, async (h) => { expect(h.crossProcess).toBe(false); });
  } finally { process.env.SCHIST_LOCK_BIN = prev; err.mockRestore(); }
});

test("finally does not hang when the helper ignores stdin EOF", async () => {
  const stubborn = writeScript("stubborn", "#!/bin/sh\necho LOCKED\nexec sleep 60\n");
  const prev = process.env.SCHIST_LOCK_BIN;
  process.env.SCHIST_LOCK_BIN = stubborn;
  try {
    const t0 = Date.now();
    await withVaultLock(vault, 1000, async (h) => { expect(h.crossProcess).toBe(true); });
    expect(Date.now() - t0).toBeLessThan(15000);
  } finally { process.env.SCHIST_LOCK_BIN = prev; }
}, 30000);

test("EXPIRED is detected even when split across chunks", async () => {
  const slow = writeScript("slow", "#!/bin/sh\necho LOCKED\nprintf 'EXPI'\nsleep 0.2\necho 'RED'\nexit 76\n");
  const prev = process.env.SCHIST_LOCK_BIN;
  process.env.SCHIST_LOCK_BIN = slow;
  try {
    await withVaultLock(vault, 1000, async (h) => {
      await new Promise((r) => setTimeout(r, 600));
      expect(() => h.assertStillHeld()).toThrow(/max-hold expired/);
    });
  } finally { process.env.SCHIST_LOCK_BIN = prev; }
}, 30000);

test("EXPIRED counts as lost at once, before the helper exits", async () => {
  // The helper prints EXPIRED as it releases the flock; it may still be alive
  // (exiting, or stuck) when the write checks, and the lock is already gone.
  const lingering = writeScript("lingering", "#!/bin/sh\necho LOCKED\necho EXPIRED\nexec cat >/dev/null\n");
  const prev = process.env.SCHIST_LOCK_BIN;
  process.env.SCHIST_LOCK_BIN = lingering;
  try {
    await withVaultLock(vault, 1000, async (h) => {
      await new Promise((r) => setTimeout(r, 300));
      expect((h as any)._child.exitCode).toBeNull();
      expect(() => h.assertStillHeld()).toThrow(/max-hold expired/);
    });
  } finally { process.env.SCHIST_LOCK_BIN = prev; }
}, 30000);

test("a helper that fails before LOCKED fails the write instead of falling back", async () => {
  _resetVaultLockWarningForTests();
  const broken = writeScript("broken", "#!/bin/sh\necho 'OSError: [Errno 37] No locks available' >&2; exit 1\n");
  const prev = process.env.SCHIST_LOCK_BIN;
  process.env.SCHIST_LOCK_BIN = broken;
  const err = jest.spyOn(console, "error").mockImplementation(() => {});
  let ran = false;
  try {
    const e = await withVaultLock(vault, 1000, async () => { ran = true; }).catch((x) => x);
    expect(e).toBeInstanceOf(VaultLockFailed);
    expect(e.message).toContain("No locks available");
    expect(ran).toBe(false);
    expect(err.mock.calls.filter((c) => String(c[0]).includes("cross-process vault lock unavailable"))).toEqual([]);
  } finally { process.env.SCHIST_LOCK_BIN = prev; err.mockRestore(); }
});

test("the timeout holder keeps its whole line, spaces included", async () => {
  const legacy = writeScript("legacy-busy", "#!/bin/sh\necho 'TIMEOUT holder=unknown (an older schist CLI holding .schist/cli-write.lock)'; exit 75\n");
  const prev = process.env.SCHIST_LOCK_BIN;
  process.env.SCHIST_LOCK_BIN = legacy;
  try {
    const e = await withVaultLock(vault, 1000, async () => {}).catch((x) => x);
    expect(e).toBeInstanceOf(VaultLockTimeout);
    expect(e.holder).toBe("unknown (an older schist CLI holding .schist/cli-write.lock)");
  } finally { process.env.SCHIST_LOCK_BIN = prev; }
});

test("the acquire backstop kills a wrapper's whole process group", async () => {
  // A wrapper that does not exec its helper: killing only the wrapper would
  // leave the grandchild alive, free to take and hold the lock.
  const pidFile = path.join(tmp, "grandchild.pid");
  const wrapperNoExec = writeScript("no-exec", `#!/bin/sh\nsleep 30 &\necho $! > '${pidFile}'\nwait\n`);
  const prev = process.env.SCHIST_LOCK_BIN;
  process.env.SCHIST_LOCK_BIN = wrapperNoExec;
  try {
    const e = await withVaultLock(vault, 100, async () => {}).catch((x) => x);
    expect(e).toBeInstanceOf(VaultLockTimeout);
    const pid = Number(fs.readFileSync(pidFile, "utf-8").trim());
    await new Promise((r) => setTimeout(r, 300));
    expect(isRunning(pid)).toBe(false);
  } finally { process.env.SCHIST_LOCK_BIN = prev; }
}, 30000);
