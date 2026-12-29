# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""Liveness probe for tests that assert a process-group kill took a
grandchild down."""

from __future__ import annotations

import os
import sys


def is_running(pid: int) -> bool:
    """Whether a process is still executing.

    ``os.kill(pid, 0)`` alone cannot tell: a process that was killed but not
    yet reaped (a zombie) still answers it. An orphaned grandchild is
    re-parented to PID 1, and in a container whose PID 1 does not reap, it
    stays a zombie for good. On Linux the state is therefore read from /proc;
    other systems use signal 0 only.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # it exists
    if sys.platform != "linux":
        return True
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            stat = f.read()
    except (FileNotFoundError, ProcessLookupError):
        return False  # reaped between the two calls
    except OSError:
        return True
    # "pid (comm) state ...": comm may hold spaces and parentheses.
    return stat[stat.rindex(b")") + 2:][:1] != b"Z"
