// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import * as fs from "fs";

/**
 * Whether a process is still executing, for tests that assert a process-group
 * kill took a grandchild down.
 *
 * `process.kill(pid, 0)` alone cannot tell: a process that was killed but not
 * yet reaped (a zombie) still answers it. An orphaned grandchild is re-parented
 * to PID 1, and in a container whose PID 1 does not reap, it stays a zombie for
 * good. On Linux the state is therefore read from /proc; other systems use
 * signal 0 only.
 */
export function isRunning(pid: number): boolean {
  // Only ESRCH means no such process; EPERM means it exists.
  try { process.kill(pid, 0); } catch (e) { if ((e as NodeJS.ErrnoException).code === "ESRCH") return false; }
  if (process.platform !== "linux") return true;
  try {
    // "pid (comm) state ...": comm may hold spaces and parentheses.
    const stat = fs.readFileSync(`/proc/${pid}/stat`, "utf-8");
    return stat.charAt(stat.lastIndexOf(")") + 2) !== "Z";
  } catch (e) {
    // Reaped between the two calls: gone. Any other error proves nothing.
    const code = (e as NodeJS.ErrnoException).code;
    return code !== "ENOENT" && code !== "ESRCH";
  }
}
