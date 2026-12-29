# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The hub's rejection log: one writer for every refusal type.

Both the pre-receive hook and the rate limiter append to
``hooks/rejected-pushes.log``. They share this module so the path, the
write step, the warning printed when the file cannot be written and the
formatting of field values cannot drift apart.

Entry format, one line per entry::

    [<iso timestamp>] <TAG> key=value key=value ...

A value is written bare when it has no space and no double quote.
Otherwise it is wrapped in double quotes. Inside either form a backslash is
written ``\\\\`` and, inside quotes, a double quote ``\\"``. Control
characters, other whitespace, line separators, invisible format characters
and undecodable bytes are written as ``\\xNN``, ``\\uNNNN`` or
``\\UNNNNNNNN`` escapes, so a value never holds a character that ends a line,
splits a field or changes how the rest is displayed. A list value is written
``[item, item]`` with each item formatted like a scalar value.

A reader splits each field on its first ``=``. The ``files`` list is the last
field of its entry, so it runs to the final ``]``. The ``... and N more``
marker that ends a long file list is the one bare value with spaces; it is
written by the code and cannot collide with a client value, because a client
value containing a space is always quoted.
"""

from __future__ import annotations

import datetime
import logging
import os
import re
import unicodedata
from pathlib import Path
from typing import Sequence, Union

# Named for the module that first wrote the log; tests and operators filter on it.
logger = logging.getLogger("schist.pre_receive")

Value = Union[str, int, float, Sequence[str]]


def sanitize_log_field(value: str) -> str:
    """Neutralize control characters before a value is printed or logged.

    The audit log is line-oriented and its entries are grepped and parsed,
    so a field that can carry a newline would split one entry into several.
    `identity` on the pinning-rejection path is the raw client-sent
    SCHIST_IDENTITY (logged BEFORE the participant-name validation), and
    filenames come from `git log -z`, which preserves embedded newlines
    (#518 review; #5 pre-existing). Replace CR/LF/other control bytes with a
    visible escape rather than dropping them.
    """
    return "".join(_escape_char(c) for c in value)


def _escape_char(c: str) -> str:
    """One character, with control bytes, format characters and undecodable
    bytes made visible.

    A filename that is not valid UTF-8 reaches us as surrogate
    escapes (U+DC80..U+DCFF, one per raw byte). Those cannot be encoded to the
    audit log or a terminal, so show them as the `\\xNN` byte they stand for.
    """
    o = ord(c)
    if 0xDC80 <= o <= 0xDCFF:
        return "\\x%02x" % (o - 0xDC00)
    if 0xD800 <= o <= 0xDFFF:
        # A lone surrogate cannot be encoded as UTF-8 either.
        return "\\u%04x" % o
    if o < 0x20 or o == 0x7F:
        return "\\x%02x" % o
    # C1 controls (U+0085 NEXT LINE among them) and the Unicode line and
    # paragraph separators end a line for JavaScript's `^` under the `m` flag,
    # which the MCP server's failure classifiers use. Left as they are, a
    # refused path could carry a forged "REJECTED: rate limit" line (#813).
    if 0x80 <= o <= 0x9F or o in (0x2028, 0x2029):
        return "\\u%04x" % o
    # Format characters are invisible, and some (U+202E RIGHT-TO-LEFT OVERRIDE)
    # reorder the text around them, so a name would look like another name.
    if o > 0x9F and unicodedata.category(c) == "Cf":
        return "\\u%04x" % o if o <= 0xFFFF else "\\U%08x" % o
    return c


# surrogateescape's stand-ins for bytes that are not UTF-8. A compiled search
# runs in C: the per-character loop it replaces took minutes of hub CPU on a
# push of many very long paths.
_UNDECODABLE_RE = re.compile("[\udc80-\udcff]")


def has_undecodable_bytes(value: str) -> bool:
    return _UNDECODABLE_RE.search(value) is not None


class Literal(str):
    """Text the writer's own code supplies (never a client or the environment),
    written as it is, such as the ``... and 5 more`` marker in a file list."""


def format_log_value(value: str) -> str:
    """One scalar field value, safe to place after ``key=`` on a log line."""
    if isinstance(value, Literal):
        return str(value)
    out = []
    for c in str(value):
        escaped = _escape_char(c)
        if c == "\\":
            out.append("\\\\")
        elif escaped == c and c != " " and c.isspace():
            # NBSP, the U+2000 spaces, U+3000 ...: a parser that splits on
            # str.split() would break a field at them.
            out.append("\\u%04x" % ord(c))
        else:
            out.append(escaped)
    text = "".join(out)
    if text == "" or " " in text or '"' in text:
        return '"' + text.replace('"', '\\"') + '"'
    return text


def _format_field(value: Value) -> str:
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(format_log_value(item) for item in value) + "]"
    return format_log_value(str(value))


def format_entry(
    tag: str,
    fields: Sequence[tuple[str, Value]],
    timestamp: str | None = None,
) -> str:
    """One log line: ``[timestamp] TAG key=value ...`` ending in a newline.

    `tag` and the keys come from the code, never from a client or the
    environment. Every value is formatted here.
    """
    if timestamp is None:
        timestamp = datetime.datetime.now(tz=datetime.timezone.utc).isoformat()
    body = " ".join(f"{key}={_format_field(value)}" for key, value in fields)
    return f"[{timestamp}] {tag} {body}\n"


def rejection_log_path(log_path: Path | None) -> Path:
    if log_path is None:
        # Default: alongside the hook in GIT_DIR/hooks/
        git_dir = os.environ.get("GIT_DIR", ".")
        log_path = Path(git_dir) / "hooks" / "rejected-pushes.log"
    return log_path


def append_log(log_path: Path, entries: list[str]) -> None:
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as f:
            f.writelines(entries)
    except (OSError, UnicodeError, ValueError) as e:
        logger.warning("Failed to write rejection log: %s", e)


def write_entries(log_path: Path | None, entries: list[str]) -> None:
    """Append already-formatted entries to the log at `log_path` (or the default)."""
    append_log(rejection_log_path(log_path), entries)
