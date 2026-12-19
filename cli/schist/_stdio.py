# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""Output-stream setup shared by the command-line entry points."""

from __future__ import annotations

import sys


def escape_unencodable_output() -> None:
    """Show text the stream's codec cannot encode as backslash escapes.

    Under an ASCII locale, a print() of an identity, key comment or path with
    non-ASCII characters otherwise aborts the command with UnicodeEncodeError
    partway through its output. Text the codec can encode is unchanged, and
    nothing read or parsed is affected: this only sets how output is written.

    Python already writes stderr with backslashreplace unless the stream is
    configured strict (PYTHONIOENCODING=ascii:strict), so for stderr this only
    makes that behavior independent of the environment.

    ``schist.viewer.build`` carries a copy of this body rather than importing
    it, because the repo shim loads that file by path with no ``schist``
    package installed. Change both together.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(errors="backslashreplace")
        except (ValueError, OSError):
            # A detached or closed stream: leave it as it is rather than fail.
            pass
