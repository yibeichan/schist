#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""schist ingestion — parse markdown vault into SQLite.

Importing this module registers a tomllib handler for `+++` frontmatter in
python-frontmatter's process-wide `frontmatter.handlers` list. That handler
cannot write TOML (`export` raises). Nothing in schist is affected: every
`frontmatter.dumps` call builds a fresh `Post`, which falls back to YAML.
"""

import argparse
import contextlib
import glob
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import frontmatter
import yaml

import tomllib
from frontmatter.default_handlers import BaseHandler as _FrontmatterBaseHandler

TomlDecodeError = tomllib.TOMLDecodeError


class _TomlFrontmatterHandler(_FrontmatterBaseHandler):
    """Reads a `+++` TOML block with the standard library's tomllib.

    python-frontmatter ships a TOML handler only when the optional `toml`
    package is importable, and schist does not depend on it. Without a
    handler a `+++` block is never parsed: its `scope` is lost and the note
    is filed under its directory's default, which can be wider. An invalid
    block raises TomlDecodeError, which skips the note like invalid YAML.
    Same boundary rule as python-frontmatter's own handler.
    """

    FM_BOUNDARY = re.compile(r"^\+{3,}\s*$", re.MULTILINE)
    START_DELIMITER = END_DELIMITER = "+++"

    def load(self, fm, **kwargs):
        return tomllib.loads(fm, **kwargs)

    def export(self, metadata, **kwargs):
        raise NotImplementedError("schist does not write TOML frontmatter")


def _register_toml_frontmatter_handler() -> None:
    """Make `frontmatter.loads` parse `+++` blocks with tomllib, replacing
    python-frontmatter's `toml`-based handler when that package is installed,
    so a note reads the same on every install."""
    kept = [
        h for h in frontmatter.handlers
        if h.__class__.__name__ != 'TOMLHandler'
        and not isinstance(h, _TomlFrontmatterHandler)
    ]
    frontmatter.handlers[:] = kept + [_TomlFrontmatterHandler()]


_register_toml_frontmatter_handler()

# A note that opens with a `+++` line (python-frontmatter's TOML boundary).
_TOML_FENCE_RE = _TomlFrontmatterHandler.FM_BOUNDARY

try:
    from .env_utils import env_flag
except ImportError:  # pragma: no cover — bare-script mode, same as below.
    try:
        from env_utils import env_flag
    except ImportError:
        # Bare-script copy with no env_utils.py sibling (#369): every
        # pre-#354 deployment is in this state after refreshing just
        # ingest.py, and a hard failure here breaks ingest on EVERY commit
        # with only a buried hook traceback. Unlike index_contract (where a
        # missing sibling must fail loudly — a guessed version re-mints the
        # #339 drift), env_flag has one correct behavior, so inline it.
        # cli/tests/test_ingest.py pins this byte-for-byte against
        # env_utils.env_flag semantics.
        def env_flag(name: str) -> bool:
            value = os.environ.get(name)
            if value is None:
                return False
            return value.strip().lower() not in {"", "0", "false", "no", "off"}

try:
    from .index_contract import INDEX_SCHEMA_VERSION
except ImportError:  # pragma: no cover — running as a bare script (a legacy
    # `.schist/ingest.py` hook copy, see sync.py's POST_COMMIT_HOOK). The
    # script's own directory is on sys.path, so a sibling index_contract.py
    # copy resolves — exactly like the sibling schema.sql this script already
    # requires. No literal fallback here: a bare-script copy old enough to
    # lack the sibling module would stamp a version its schema.sql doesn't
    # match, and failing loudly beats silently re-minting the #339 drift.
    from index_contract import INDEX_SCHEMA_VERSION

SKIP_DIRS = {'.git', '.schist'}


def in_skipped_dir(rel: Path) -> bool:
    """True when a RESOLVED vault-relative path lies in .git or .schist, in any
    case: on a case-insensitive filesystem `.GIT` names `.git`. MCP's
    inReservedDir is pinned to it by schema/reserved-dir-parity.json."""
    return any(part.casefold() in SKIP_DIRS for part in rel.parts)


def link_reaches_skipped_dir(rel: Path, resolved_rel: Path) -> bool:
    """True when a symlink led `rel` into .git or .schist. A path reached
    without a link is left to the filter on its own spelling."""
    return resolved_rel != rel and in_skipped_dir(resolved_rel)


ROOT_SUPPORT_DOCS = {'readme.md', 'schema.md', 'tags.md', 'conventions.md'}
# CONNECTION_RE is defined below _SLUG_WS_CHARS — it is built from the same
# explicit whitespace class (#338).

# Frontmatter fields whose presence marks a note as a paper (copied into
# paper_metadata). Pinned to schema/frontmatter-contract.json's
# `appliesTo: papers` set by cli/tests/test_frontmatter_contract.py —
# update the contract when this set changes.
PAPER_FIELDS = {
    'authors',
    'year',
    'venue',
    'type',
    'doi',
    'arxiv_id',
    'pubmed_pmid',
    'bibtex_key',
    'url',
    'verification',
}


# Explicit whitespace set shared verbatim with mcp-server's
# normalizeConceptSlug (tools.ts). Python's \s and JS's \s disagree at the
# edges — Python adds U+001C–U+001F (C0 separators) and U+0085 (NEL), JS adds
# U+FEFF (ZWNBSP) — exactly the cross-language drift family that caused #303.
# This is the UNION of both engines' sets (30 codepoints), so either
# language's notion of whitespace becomes a slug separator.
# schema/concept-slug-parity.json pins both implementations to the same
# table. #318.
_SLUG_WS_CHARS = (
    '\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x85\xa0\u1680'
    '\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007'
    '\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff'
)
# Edge-stripping uses str.strip(chars) — LINEAR — not a `^[ws]+|[ws]+$`
# regex, which backtracks quadratically over interior whitespace runs
# (20s on a 100k-space concept string; reachable from agent-supplied
# frontmatter, and ingest runs after every write).
_SLUG_WS_RUN = re.compile(f'[{re.escape(_SLUG_WS_CHARS)}]+')

# Connection lines use the same explicit whitespace union: native \s / \S
# membership differs between Python and JS (see _SLUG_WS_CHARS above), so the
# two languages' CONNECTION_REs parsed divergent codepoints differently —
# e.g. a NEL (U+0085) separator produced an edge under Python's \s but not
# under JS's (#338). `\s` becomes the explicit class, `\S` its negation;
# The context group is [^\n\r]*, not `.*`, because JS's `.` stops at
# U+2028/U+2029, which can sit inside a line. Otherwise the semantics are
# identical. schema/connection-line-parity.json pins
# this regex against mcp-server/src/markdown-parser.ts's CONNECTION_RE.
_WS_CLASS = f'[{re.escape(_SLUG_WS_CHARS)}]'
_NON_WS_CLASS = f'[^{re.escape(_SLUG_WS_CHARS)}]'
CONNECTION_RE = re.compile(
    f'^-{_WS_CLASS}+({_NON_WS_CLASS}+):{_WS_CLASS}+({_NON_WS_CLASS}+)'
    f'(?:{_WS_CLASS}+"([^"]*)")?(?:{_WS_CLASS}+—{_WS_CLASS}+([^\\n\\r]*))?$'
)

# The connections rule, shared by every reader and writer of a note's
# `## Connections` section (parse_connections here; markdown_io's insert and
# append; the concept checks and `schist schema --validate` in commands.py).
# It lives in ingest.py, not markdown_io, because the bare-script hook copy of
# this file cannot import markdown_io. mcp-server/src/markdown-parser.ts
# mirrors it (scanConnections and friends); schema/connection-line-parity.json
# pins the two, and mcp-server/tests/connection-marked.test.ts checks every
# edge either reader finds against marked 12.0.2, the renderer the viewer
# uses.
#
# The rule is conservative by construction. It indexes an edge only where
# the viewer shows it as a top-level list item under the `## Connections`
# heading, and when a note holds Markdown whose rendering the rule does not
# follow, it indexes nothing from that note and reports why
# (ConnectionScan.problem; `schist schema --validate` and the MCP server's
# get_note show it, and the writers refuse to edit the section).
#
# The rule reads the note body as connection_body returns it: CRLF and CR
# become LF, the text after the frontmatter's closing line (note_body_offset),
# without leading and trailing blank lines. Ingest stores exactly that text
# in docs.body, and the viewer renders it unchanged. Lines are split on LF.
# - The heading is the first line that is exactly `## Connections` at column
#   0, optionally followed by spaces or tabs, outside a fence.
# - The section ends at the next line of 0-3 spaces, 1-6 `#`, then whitespace
#   (_SLUG_WS_CHARS) or the end of the line: any ATX heading, of any level,
#   empty or not. Otherwise it runs to the end of the body.
# - A fence opens on a line of 0-3 spaces, then 3+ backticks or 3+ tildes, then
#   an optional info word of ASCII letters, digits and `_+.#-`, then optional
#   spaces. It closes on the first later line that is the same spaces and the
#   same run, then optional spaces; every line between must be blank or start
#   with the same spaces, and none may start, after spaces and tabs, with
#   ``` or ~~~. Lines from opener to closer are never a heading, an edge or a
#   section end. An opener indented 4+ spaces is not skipped (after a
#   paragraph marked reads it as paragraph text), so it is a problem.
# - Problems, from the body start to the end of the section: a line holding
#   U+000B, U+000C, U+001C-U+001F, U+0085, U+2028 or U+2029; a line that
#   starts, after spaces and tabs, with ``` or ~~~ and is not part of a
#   fence as above; a line that starts, after spaces and tabs, with `<`; a
#   line that starts, after spaces and tabs, with `[` unless its first
#   unescaped `]` comes before any other `[` and is not followed by `:` (so
#   it cannot open a link reference definition, whose label and title can
#   run over later lines).
# - Problems inside the section, outside fences: a line that starts, after
#   spaces and tabs, with `>`; a non-blank line indented by a tab or 4+
#   spaces; a non-blank line made only of `-`, `=`, `*`, `_`, `+`, `|`, `:`,
#   spaces and tabs, ignoring _SLUG_WS_CHARS at either end (setext
#   underlines, thematic breaks, table delimiter rows); a list marker
#   followed by a tab or 4+ spaces; a list marker whose content starts with
#   `#` or `>` (a heading or block quote inside the item).
# - An edge line, in the section and outside fences: `-` at column 0, 1-3
#   spaces, then text that, trimmed with the explicit _SLUG_WS_CHARS set,
#   matches CONNECTION_RE with a type that starts with an ASCII letter or
#   digit and a target that does not start with `[`.
#
# Every step is one pass over the lines, so reading a note is linear in its
# size.
#
# CONNECTIONS_RULE_VERSION is bumped whenever this rule changes; `schist
# doctor` compares it against a hand-provisioned .schist/ingest.py hook copy.
CONNECTIONS_RULE_VERSION = 2
CONNECTIONS_HEADING_TEXT = '## Connections'
_CONNECTIONS_HEADING_RE = re.compile(r'## Connections[ \t]*')
_SECTION_END_RE = re.compile(f' {{0,3}}#{{1,6}}(?:{_WS_CLASS}|$)')
_FENCE_OPEN_RE = re.compile(r'( {0,3})(`{3,}|~{3,})[A-Za-z0-9_+.#-]* *')
_FENCE_LIKE_RE = re.compile(r'[ \t]*(?:```|~~~)')
_LIST_MARKER_WS_RE = re.compile(r'[ \t]*(?:[-+*]|[0-9]{1,9}[.)])([ \t]+)')
_EDGE_PREFIX_RE = re.compile(r'- {1,3}[^ \t]')
# Characters a renderer reads as a line break or that Python's
# str.splitlines() splits on, but a Markdown line does not end at.
_NON_MARKDOWN_SEPARATORS = '\x0b\x0c\x1c\x1d\x1e\x1f\x85\u2028\u2029'
_NON_MARKDOWN_SEPARATOR_RE = re.compile(f'[{_NON_MARKDOWN_SEPARATORS}]')
_RULE_LINE_CHARS = frozenset('-=*_+|: \t')
_ASCII_ALNUM = frozenset(
    'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789'
)


def is_indexable_connection_type(conn_type: str) -> bool:
    """True when the connection rule can index an edge of this type: it
    starts with an ASCII letter or digit (connection_line_edge). A vocabulary
    entry that does not is ignored. markdown-parser.ts
    isIndexableConnectionType is its twin."""
    return conn_type != '' and conn_type[0] in _ASCII_ALNUM


class ConnectionScan:
    """What the connection rule finds in a list of lines.

    heading: index of the `## Connections` heading, or None. When a problem
        comes before it, the first later line of that shape, fenced or not;
        a problem inside a closed fence whose extent readers cannot disagree
        on (_fence_extent_agreed) resumes the search after that fence.
    end: index of the line that ends the section, or len(lines).
    edges: (line index, {'type', 'target', 'context'}) for each edge line,
        always empty when `problem` is set.
    problem: (line index, reason) for the first line that stops the note's
        edges from being indexed, or None.
    """

    __slots__ = ('heading', 'end', 'edges', 'problem')

    def __init__(self, heading, end, edges, problem):
        self.heading = heading
        self.end = end
        self.edges = edges
        self.problem = problem


def is_connections_heading(line: str) -> bool:
    """True when `line` (already split, no terminator) has the shape of the
    connections heading. It says nothing about fences; scan_connections
    checks them."""
    return _CONNECTIONS_HEADING_RE.fullmatch(line) is not None


def is_section_end(line: str) -> bool:
    """True when `line` has the shape of an ATX heading, which ends a
    connections section."""
    return _SECTION_END_RE.match(line) is not None


def trim_connection_ws(text: str) -> str:
    """Trim the explicit whitespace union shared with markdown-parser.ts."""
    return text.strip(_SLUG_WS_CHARS)


def normalize_newlines(text: str) -> str:
    """Turn CRLF and CR into LF, as Python's text-mode file reads do. Every
    connection reader and writer starts here, and the MCP server reads note
    files the same way (markdown-parser.ts normalizeNewlines)."""
    return text.replace('\r\n', '\n').replace('\r', '\n')


def _fence_end(lines: list[str], i: int) -> int | None:
    """If lines[i] opens a fence the rule accepts, the index of its closing
    line, else None."""
    m = _FENCE_OPEN_RE.fullmatch(lines[i])
    if m is None:
        return None
    prefix, run = m.group(1), m.group(2)
    for j in range(i + 1, len(lines)):
        ln = lines[j]
        if ln.strip(' \t') == '':
            continue
        if not ln.startswith(prefix):
            return None
        if _FENCE_LIKE_RE.match(ln):
            rest = ln[len(prefix):]
            if rest.startswith(run) and rest[len(run):].strip(' ') == '':
                return j
            return None
    return None


def _fence_extent_agreed(lines: list[str], i: int, close: int) -> bool:
    """True when every reader finds the fence at lines[i..close] where the
    rule does: no line inside it, split at the characters a reader may take
    for a line break (_NON_MARKDOWN_SEPARATORS), leaves a piece that starts
    like a fence line and could close it early, and the line with the
    characters deleted does not start like one either. The opener and the closer
    hold no such character (they match _FENCE_OPEN_RE and the closer's own
    pattern in full)."""
    for j in range(i + 1, close):
        parts = _NON_MARKDOWN_SEPARATOR_RE.split(lines[j])
        for part in parts[1:]:
            if part.lstrip(' \t').startswith(('```', '~~~')):
                return False
        # A reader that deletes the characters joins fence characters they
        # split (a backtick, U+0085, two backticks).
        if len(parts) > 1 and ''.join(parts).lstrip(' \t').startswith(('```', '~~~')):
            return False
    return True


def _may_open_definition(s: str) -> bool:
    """For a line starting with `[`: False only when its first unescaped
    `]` comes before any other `[` and is not followed by `:`, so the line
    cannot start a link reference definition (whose label may run onto later
    lines). `[text](url)` and `[text] more` are safe; `[label]: /url`,
    `[a [b]`, `[a\\]` and `[open` are not."""
    i = 1
    n = len(s)
    while i < n:
        c = s[i]
        if c == '\\':
            i += 2
            continue
        if c == '[':
            return True
        if c == ']':
            return s[i + 1:i + 2] == ':'
        i += 1
    return True


def _line_problem(line: str, in_section: bool) -> str | None:
    """Why `line` stops a note's edges from being indexed, or None. Fences
    are handled by scan_connections before this is called."""
    if _NON_MARKDOWN_SEPARATOR_RE.search(line):
        ch = _NON_MARKDOWN_SEPARATOR_RE.search(line).group(0)
        return (
            f'the line holds U+{ord(ch):04X}, which some readers take as a '
            'line break and Markdown does not'
        )
    s = line.lstrip(' \t')
    if s.startswith('```') or s.startswith('~~~'):
        return (
            'a fence the connection rule does not follow (it must open with at '
            'most 3 spaces of indentation and close with the same run at the '
            'same indentation, with an info word of letters, digits and _+.#- '
            'only)'
        )
    if s.startswith('<'):
        return 'the line starts with "<" (HTML)'
    if s.startswith('[') and _may_open_definition(s):
        return 'the line starts like a link reference definition ("[label]:")'
    if not in_section or s == '':
        return None
    if s.startswith('>'):
        return 'a block quote in the Connections section'
    lead = line[:len(line) - len(s)]
    if '\t' in lead or len(lead) >= 4:
        return 'a line indented by a tab or 4+ spaces in the Connections section'
    # Whitespace at either end does not count: marked trims the end of a
    # list's last item with JS trimEnd(), so `=` + U+FEFF underlines it.
    rule = trim_connection_ws(s)
    if rule and all(c in _RULE_LINE_CHARS for c in rule):
        return (
            'a line of only "-", "=", "*", "_", "+", "|" or ":" in the '
            'Connections section (a heading underline, rule or table)'
        )
    m = _LIST_MARKER_WS_RE.match(line)
    if m is not None:
        ws = m.group(1)
        if '\t' in ws or len(ws) >= 4:
            return (
                'a list marker followed by a tab or 4+ spaces in the '
                'Connections section'
            )
        # Past nested markers too (`- - ## x` is a heading in an item).
        pos = m.end()
        nested = _LIST_MARKER_WS_RE.match(line, pos)
        while nested is not None:
            pos = nested.end()
            nested = _LIST_MARKER_WS_RE.match(line, pos)
        if line[pos:].startswith(('#', '>')):
            return (
                'a list item that holds a heading or a block quote in the '
                'Connections section'
            )
    return None


def connection_line_edge(line: str) -> dict | None:
    """The edge `line` carries under the connection rule, or None: `-` at
    column 0, 1-3 spaces, then CONNECTION_RE on the trimmed line, a type that
    starts with an ASCII letter or digit, and a target that is not a bracket
    reference (`[moltbook]`, `[[wiki-note]]`, #415). Whether the line is in a
    section is scan_connections's business."""
    if not _EDGE_PREFIX_RE.match(line):
        return None
    m = CONNECTION_RE.match(trim_connection_ws(line))
    if m is None:
        return None
    conn_type, target, quoted_ctx, dash_ctx = m.groups()
    if conn_type[0] not in _ASCII_ALNUM or target.startswith('['):
        return None
    return {
        'type': conn_type,
        'target': target,
        'context': quoted_ctx or dash_ctx or None,
    }


def scan_connections(lines: list[str], start: int = 0) -> ConnectionScan:
    """Apply the connection rule to `lines` (LF-split, see
    normalize_newlines), ignoring lines before `start` (a writer passes the
    frontmatter's line count, note_body_start_line). One pass."""
    n = len(lines)
    heading = None
    end = n
    edges: list[tuple[int, dict]] = []
    problem = None
    # Where the search for a later heading starts when the problem sits in a
    # fence all readers agree on: after that fence.
    resume = None
    i = start
    while i < n:
        line = lines[i]
        in_section = heading is not None
        if in_section and is_section_end(line):
            end = i
            break
        close = _fence_end(lines, i)
        if close is not None:
            for j in range(i, close + 1):
                if _NON_MARKDOWN_SEPARATOR_RE.search(lines[j]):
                    problem = (j, _line_problem(lines[j], False))
                    if _fence_extent_agreed(lines, i, close):
                        resume = close + 1
                    break
            if problem is not None:
                break
            i = close + 1
            continue
        if not in_section and is_connections_heading(line):
            heading = i
            i += 1
            continue
        reason = _line_problem(line, in_section)
        if reason is not None:
            problem = (i, reason)
            break
        if in_section:
            edge = connection_line_edge(line)
            if edge is not None:
                edges.append((i, edge))
        i += 1
    if problem is not None:
        edges = []
        if heading is None:
            # Report whether a heading follows, so the problem can be shown.
            for k in range(problem[0] + 1 if resume is None else resume, n):
                if is_connections_heading(lines[k]):
                    heading = k
                    break
        end = n
        if heading is not None:
            for k in range(max(heading, problem[0]) + 1, n):
                if is_section_end(lines[k]):
                    end = k
                    break
    return ConnectionScan(heading, end, edges, problem)


def has_connections_heading(body: str) -> bool:
    """True when `body` has a connections heading line (found even after a
    problem, so a concept body with one is refused either way).
    markdown-parser.ts hasConnectionsHeading is its twin."""
    return scan_connections(split_connection_lines(normalize_newlines(body))).heading is not None


def _fenced_lines(lines: list[str]) -> set[int]:
    """Indexes of the lines inside fences the rule skips (opener to closer),
    found the way scan_connections finds them. One pass."""
    out: set[int] = set()
    i = 0
    while i < len(lines):
        close = _fence_end(lines, i)
        if close is None:
            i += 1
            continue
        out.update(range(i, close + 1))
        i = close + 1
    return out


def connections_heading_near_misses(
    lines: list[str], heading: int | None = None, problem: bool = False,
    section_failed: bool = False,
) -> list[tuple[int, str]]:
    """Lines whose stripped text starts with `## Connections` (the earlier,
    looser heading rule) that the current rule does not take as the heading,
    each with the reason. `heading` is the heading scan_connections found on
    the same lines (or None), and `problem` whether that heading was found by
    searching past a problem: then no section is read, so a later heading is
    not reported as ignored for being later (the caller already says no
    connections are indexed). `section_failed` is set when the first section
    holds the problem: a later heading is then reported without saying the
    first section is read, since nothing is indexed from it.
    `schist schema --validate` warns on these."""
    out: list[tuple[int, str]] = []
    fenced: set[int] | None = None
    for i, ln in enumerate(lines):
        if not ln.strip().startswith(CONNECTIONS_HEADING_TEXT):
            continue
        if is_connections_heading(ln):
            if fenced is None:
                fenced = _fenced_lines(lines)
            if heading is None or i < heading or i in fenced:
                out.append((i, 'inside a fenced code block, so it is not a heading'))
            elif i > heading and not problem:
                out.append((
                    i,
                    'a later ## Connections heading, which is not read either'
                    if section_failed else
                    'a later ## Connections heading; only the first section is read',
                ))
            continue
        indent = ln[:len(ln) - len(ln.lstrip())]
        if indent.strip(' \t'):
            odd = next(c for c in indent if c not in ' \t')
            out.append((
                i,
                f'starts with U+{ord(odd):04X}, which is not a space or tab, '
                'so the line is not a heading',
            ))
        elif indent:
            out.append((i, 'indented (the heading must start at column 0)'))
        else:
            out.append((
                i, f"heading text is not exactly '{CONNECTIONS_HEADING_TEXT}'",
            ))
    return out


# str.isspace() (and Python's re `\s`): the whitespace python-frontmatter's
# text.strip() and FM_BOUNDARY `\s*` use. markdown-parser.ts carries the same
# string; schema/frontmatter-boundary-parity.json pins both.
PY_WHITESPACE = (
    '\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x85\xa0 '
    '        '
    '       　'
)

_CM_LINE_END_RE = re.compile(r'\r\n|\r|\n')


def split_connection_lines(text: str) -> list[str]:
    """Split on CommonMark line endings only (\\n, \\r\\n, \\r), the way a
    Markdown renderer does. VT, FF, U+001C-U+001E, NEL, LS and PS stay inside
    a line. A final line ending adds no empty line (like str.splitlines()).
    Every connection reader and writer splits with this; markdown-parser.ts
    splitConnectionLines is its twin."""
    if not text:
        return []
    parts = _CM_LINE_END_RE.split(text)
    if parts[-1] == '':
        parts.pop()
    return parts


def _delimiter_match(s: str, p: int, kind: str) -> int | None:
    """If a frontmatter boundary of `kind` starts at line start `p` of `s`,
    return where python-frontmatter's FM_BOUNDARY match ends, else None.
    YAML is `^-{3,}\\s*$` and TOML `^\\+{3,}\\s*$` (re.MULTILINE, so `$` is
    only before "\\n" or at the end); JSON is `^(?:{|})$`."""
    n = len(s)
    if kind == 'json':
        if p < n and s[p] in '{}' and (p + 1 == n or s[p + 1] == '\n'):
            return p + 1
        return None
    ch = '-' if kind == 'yaml' else '+'
    q = p
    while q < n and s[q] == ch:
        q += 1
    if q - p < 3:
        return None
    e = q
    while e < n and s[e] in PY_WHITESPACE:
        e += 1
    if e == n:
        return n  # greedy `\\s*` reaches the end
    last_nl = s.rfind('\n', q, e)
    return None if last_nl == -1 else last_nl


def note_body_offset(text: str) -> int:
    """Index in `text` where the note body starts: just after the frontmatter's
    closing line. This is python-frontmatter's rule (what ingest parses
    metadata with), written out so markdown-parser.ts frontmatterLength can
    match it exactly: turn CRLF and CR into LF (as a text-mode file read
    does; ingest and the MCP server read note files that way, see
    normalize_newlines), strip str.isspace() whitespace,
    detect YAML (`---`), then JSON (`{`), then TOML (`+++`) on the first line,
    and close at the next boundary line. 0 when there is no frontmatter (a
    BOM before `---` means none) or it is never closed (python-frontmatter
    then treats the whole text as the body). Unlike post.content, the body is
    not stripped, so a body that opens with an indented line keeps its
    indentation. schema/frontmatter-boundary-parity.json pins this in both
    languages.
    """
    # CR alone becomes LF too (same length, so offsets map back as below).
    norm = normalize_newlines(text)
    lead = 0
    while lead < len(norm) and norm[lead] in PY_WHITESPACE:
        lead += 1
    end = len(norm)
    while end > lead and norm[end - 1] in PY_WHITESPACE:
        end -= 1
    s = norm[lead:end]
    for kind in ('yaml', 'json', 'toml'):
        first = _delimiter_match(s, 0, kind)
        if first is not None:
            break
    else:
        return 0
    p = s.find('\n', first)
    while p != -1:
        start = p + 1
        if _delimiter_match(s, start, kind) is not None:
            nl = norm.find('\n', lead + start)
            off = len(norm) if nl == -1 else nl + 1
            # Map the offset in `norm` back onto `text`: each CRLF before it
            # was one character shorter in `norm`.
            pairs = 0
            i = text.find('\r\n')
            while i != -1 and i - pairs < off:
                pairs += 1
                i = text.find('\r\n', i + 2)
            return off + pairs
        p = s.find('\n', start)
    return 0


def note_body_start_line(text: str) -> int:
    """Number of split_connection_lines lines before the body (see
    note_body_offset). Writers pass it as scan_connections's `start`."""
    return len(split_connection_lines(text[:note_body_offset(text)]))


def _normalize_concept_slug(value: str) -> str:
    """Mirror mcp-server normalizeConceptSlug: strip edge whitespace,
    lowercase, collapse each whitespace RUN to one dash (not just single
    spaces). The run-collapse matters: delete_note's cascade compares slugs
    it normalizes in TS against slugs this function stored in the index, and
    a `foo--bar` / `foo-bar` skew silently leaves dangling refs. See #303."""
    return _SLUG_WS_RUN.sub('-', value.strip(_SLUG_WS_CHARS).lower())


def _normalize_tag(value: str) -> str:
    return value.strip().lstrip('#').strip()


def _default_schema_path() -> Path:
    return Path(__file__).parent / 'default.yaml'


class SchemaConfigError(RuntimeError):
    """A schema-config problem the OPERATOR can act on, as opposed to a defect.

    Two conditions reach a user this way: a packaged ``default.yaml`` that is
    missing or defines no usable ``directories`` (a broken install), and a
    schema config that cannot be read or parsed. Both used to surface as a
    bare ``RuntimeError``, which the console-script entrypoints did not catch
    — so an actionable "reinstall the CLI" message arrived as a raw Python
    traceback, indistinguishable from an internal crash to a reader or to an
    agent parsing stderr (#603).

    Subclasses ``RuntimeError`` deliberately. The two ``except (OSError,
    RuntimeError)`` symlink-loop guards, and any caller written against the
    older contract, keep working unchanged; the narrower type only lets the
    entrypoints tell "the install is broken" apart from "this is a bug",
    which must still surface its traceback rather than be dressed up as
    operator error.
    """


def _read_schema_config(path: Path) -> dict:
    """Parse a schema config, reporting every failure as the same RuntimeError.

    Both reads in ``_configured_content_roots`` go through here.  The fallback
    read used to be bare, so a vault with no ``schist.yaml`` — the common case,
    and the only one that reaches the fallback at all — surfaced a raw
    ``OSError`` where the guarded first read promised a ``RuntimeError`` (#578).
    """
    try:
        parsed = yaml.safe_load(path.read_text(encoding='utf-8')) or {}
    except (yaml.YAMLError, OSError, UnicodeDecodeError) as e:
        raise SchemaConfigError(f'could not read schema config {path}: {e}') from e
    return parsed if isinstance(parsed, dict) else {}


def _configured_content_roots(vault: Path) -> set[str]:
    """Return configured top-level content directories for this vault.

    ``schist.yaml`` is the write-side boundary used by both CLI and MCP.  The
    derived index must honor the same boundary; otherwise repository support
    files (README, shared skills, CI documentation) silently become notes and
    make schema validation impossible to use as a quality gate.
    """
    vault_schema = vault / 'schist.yaml'
    default_path = _default_schema_path()
    config_path = vault_schema if vault_schema.exists() else default_path
    parsed = _read_schema_config(config_path)

    directories = parsed.get('directories')
    if not isinstance(directories, list):
        # Fall back to the packaged canonical list, whose `directories` is a
        # dict.  When config_path IS default.yaml we already hold that parse:
        # re-reading the same file was redundant, and the gap between the two
        # reads was a window in which the file could change underneath us.
        default = parsed if config_path == default_path else _read_schema_config(default_path)
        canonical = default.get('directories') or {}
        if isinstance(canonical, dict):
            directories = list(canonical.values())
        elif isinstance(canonical, list):
            directories = canonical
        else:
            # A scalar would otherwise be iterated CHARACTERWISE below, making
            # roots like {'n', 'o', 't', ...} — every real directory excluded,
            # no error.
            directories = []
        if not directories:
            # The packaged list is the last authority; if it yields nothing,
            # every file below the vault root is excluded (see the roots check
            # in `ingest`) and the index comes out near-empty with no error.
            # That is the same class of defect as #574 in the other direction,
            # and it means a broken install rather than a choice: an explicit
            # `directories: []` in schist.yaml is a list, so it never reaches
            # here. Fail loud instead.
            raise SchemaConfigError(
                f'no content directories configured: {default_path} defines no usable '
                '`directories`. The packaged schema config is missing or corrupt; '
                'reinstall the CLI (`uv tool install --reinstall <path-to-cli>`).',
            )

    roots = set()
    for value in directories or []:
        parts = Path(str(value).rstrip('/')).parts
        if parts:
            roots.add(parts[0].casefold())
    return roots


# Authority tiers for a concept definition, LOWER wins. Four tiers: a direct
# child of `concepts/`, a file in one of its subdirectories, the case-folded
# `Concepts/` axis, and everything else. The case-folded tier is separate
# from the literal axis because `concepts/` and `Concepts/` are the SAME
# directory on a case-insensitive filesystem (APFS/HFS+) but DIFFERENT ones on a
# case-sensitive filesystem (ext4 — the hub). Collapsing the two axis tiers
# into one would let `Concepts/x.md`, which sorts BEFORE `concepts/x.md`, take
# the slug from the literal axis on ext4 — the very hijack this ranking exists
# to prevent.
CONCEPT_AXIS_EXACT = 1      # `concepts/<file>.md` — the reserved axis, always wins
CONCEPT_AXIS_SUBDIR = 2     # `concepts/<dir>/…/<file>.md` — on the axis, below a direct child
CONCEPT_AXIS_CASEFOLD = 3   # `Concepts/` — the reserved axis on APFS/HFS+ only
CONCEPT_AXIS_NONE = 4       # a `concept:`-keyed file anywhere else


def _concept_axis_rank(rel: Path) -> int:
    """Authority rank of the concept definition at `rel` (lower wins).

    Sort order is NOT a proxy for authority: ANY directory sorting before
    `concepts/` — `Archive/`, `Papers/`, `2026-inbox/`, anything capitalized,
    since uppercase precedes lowercase in ASCII — is processed first. Ranking
    by path instead of arrival order is what keeps the reserved axis
    authoritative regardless of what else claims the slug.
    """
    if len(rel.parts) > 1:
        top = rel.parts[0]
        if top == 'concepts':
            # A file in a subdirectory is still a concept, but must not
            # outrank `concepts/<slug>.md`: `sorted()` visits
            # `concepts/algorithms/x.md` before `concepts/x.md`, so equal
            # rank let the nested file take the slug (#505).
            return CONCEPT_AXIS_EXACT if len(rel.parts) == 2 else CONCEPT_AXIS_SUBDIR
        if top.casefold() == 'concepts':
            return CONCEPT_AXIS_CASEFOLD
    return CONCEPT_AXIS_NONE


# A `#tag` in a flow collection: `#`, then characters other than the shared
# whitespace union (not either engine's own \s), `,`, `]` and `}`. Matched at
# a position (match(line, i)), never on a slice, so the patch is linear.
_FLOW_HASHTAG_RE = re.compile(f'#[^{re.escape(_SLUG_WS_CHARS)},\\]\\}}]+')


def _opens_quoted_scalar(last_significant: str) -> bool:
    return last_significant in {'', '[', '{', ',', ':'}


def _trailing_backslashes(line: str, i: int) -> int:
    count = 0
    j = i - 1
    while j >= 0 and line[j] == '\\':
        count += 1
        j -= 1
    return count


def _quote_flow_hashtags(line: str) -> str:
    """Quote unquoted #tags inside YAML flow collections before YAML parsing."""
    if '#' not in line or ('[' not in line and '{' not in line):
        return line

    result: list[str] = []
    flow_depth = 0
    in_single = False
    in_double = False
    last_significant = ''

    i = 0
    while i < len(line):
        ch = line[i]

        if in_single:
            if ch == "'":
                if i + 1 < len(line) and line[i + 1] == "'":
                    result.append("''")
                    i += 2
                    continue
                in_single = False
                last_significant = "'"
            result.append(ch)
            i += 1
            continue

        if in_double:
            if ch == '"' and _trailing_backslashes(line, i) % 2 == 0:
                in_double = False
                last_significant = '"'
            result.append(ch)
            i += 1
            continue

        if ch == "'" and _opens_quoted_scalar(last_significant):
            in_single = True
            last_significant = "'"
            result.append(ch)
            i += 1
            continue
        if ch == '"' and _opens_quoted_scalar(last_significant):
            in_double = True
            last_significant = '"'
            result.append(ch)
            i += 1
            continue
        if ch in {'[', '{'}:
            flow_depth += 1
            last_significant = ch
            result.append(ch)
            i += 1
            continue
        if ch in {']', '}'}:
            if flow_depth > 0:
                flow_depth -= 1
            last_significant = ch
            result.append(ch)
            i += 1
            continue
        if ch == '#' and flow_depth > 0:
            match = _FLOW_HASHTAG_RE.match(line, i)
            if match:
                tag = match.group(0)
                result.append(f'"{tag}"')
                last_significant = tag[-1]
                i += len(tag)
                continue

        result.append(ch)
        if ch not in {' ', '\t'}:
            last_significant = ch
        i += 1

    return ''.join(result)


def patch_frontmatter_flow_hashtags(content: str) -> str:
    """Quote `#tags` in YAML flow collections of the frontmatter before YAML
    parsing; mcp-server parseNote applies the same patch.

    Only the frontmatter is patched: the text before note_body_offset (the
    rule python-frontmatter splits by), and only when it is YAML (`---`).
    The body is never changed, so the connections and docs.body come from
    the note's own text, as every MCP server path reads it.
    markdown-parser.ts patchFrontmatterFlowHashtags is its twin."""
    offset = note_body_offset(content)
    head = content[:offset]
    if not head.lstrip(PY_WHITESPACE).startswith('---'):
        return content
    lines = head.split('\n')
    patched_lines = [_quote_flow_hashtags(ln) for ln in lines]
    if patched_lines == lines:
        return content
    return '\n'.join(patched_lines) + content[offset:]


def scan_note_connections(text: str) -> tuple[list[str], ConnectionScan]:
    """The connection rule applied to a whole note file's text: its lines
    (LF-split after normalize_newlines) and the scan of its body, with line
    indexes into those lines. Writers use this; it finds the same edges as
    parse_connections(connection_body(text))."""
    text = normalize_newlines(text)
    lines = split_connection_lines(text)
    return lines, scan_connections(lines, note_body_start_line(text))


def connection_body(text: str) -> str:
    """The note body the connection rule reads, and the text ingest stores in
    docs.body for the viewer to render: CRLF and CR turned into LF, the text
    after the frontmatter's closing line (note_body_offset), without leading
    and trailing blank lines (lines of only spaces and tabs). Nothing else is
    stripped, so the viewer renders the lines the rule read.
    markdown-parser.ts connectionBody is its twin."""
    text = normalize_newlines(text)
    lines = text[note_body_offset(text):].split('\n')
    a, b = 0, len(lines)
    while a < b and lines[a].strip(' \t') == '':
        a += 1
    while b > a and lines[b - 1].strip(' \t') == '':
        b -= 1
    return '\n'.join(lines[a:b])


def parse_connection_lines(body: str) -> list[tuple[int, dict]]:
    """Edges of the ## Connections section of a note body (see
    scan_connections for the rule), each with its index in
    split_connection_lines(normalize_newlines(body)). Empty when the rule
    finds a problem."""
    return scan_connections(split_connection_lines(normalize_newlines(body))).edges


def parse_connections(body: str) -> list[dict]:
    """Extract connections from the ## Connections section of a note body,
    as connection_body returns it."""
    return [edge for _i, edge in parse_connection_lines(body)]


def title_from_filename(filename: str) -> str:
    """Derive title from filename: 2026-03-26-foo-bar.md -> foo bar."""
    stem = Path(filename).stem
    # Strip leading date pattern
    stem = re.sub(r'^\d{4}-\d{2}-\d{2}-?', '', stem)
    return stem.replace('-', ' ').strip() or stem


def _string_or_none(value) -> str | None:
    if isinstance(value, str):
        return value if value else None
    if value is not None and not isinstance(value, (list, dict)):
        return str(value)
    return None


def _int_or_none(value) -> int | None:
    # bool is an int subclass: `year: true` must coerce to NULL, not store 1.
    if isinstance(value, bool):
        return None
    # isdecimal, NOT isdigit: superscripts like "²" are isdigit()-True but
    # int() rejects them (ValueError aborted the whole rebuild pre-#351);
    # isdecimal() is False for them and True for exactly the digits int()
    # parses (including e.g. Arabic-Indic "٢٠٢٠").
    if isinstance(value, str) and value.isdecimal():
        value = int(value)
    if isinstance(value, int):
        # SQLite INTEGER is signed 64-bit; a wider Python int raises
        # OverflowError at bind time, which would savepoint-drop the WHOLE
        # note — coerce out-of-range values to NULL like every other
        # invalid year instead.
        return value if -(2**63) <= value < 2**63 else None
    return None


def _authors_json(value) -> str | None:
    if isinstance(value, list):
        authors = [a for a in value if isinstance(a, str) and a]
        return json.dumps(authors) if authors else None
    if isinstance(value, str) and value:
        return json.dumps([value])
    return None


def _verification_sources_json(value) -> str | None:
    sources: list[str] = []
    if isinstance(value, list):
        for item in value:
            if isinstance(item, str) and item:
                sources.append(item)
            if isinstance(item, dict) and item:
                for key, val in item.items():
                    sources.append(f'{key}:{val}' if val is not None else str(key))
        return json.dumps(sources) if sources else None
    if isinstance(value, str) and value:
        return json.dumps([value])
    return None


def paper_metadata_from_frontmatter(meta: dict, rel: Path) -> tuple | None:
    """Return a paper_metadata row tuple for paper-like frontmatter."""
    is_paper_path = len(rel.parts) > 1 and rel.parts[0] == 'papers'
    has_paper_fields = any(field in meta for field in PAPER_FIELDS)
    if not is_paper_path and not has_paper_fields:
        return None

    verification = meta.get('verification')
    if not isinstance(verification, dict):
        verification = {}
    verified_date = _string_or_none(verification.get('verified_on'))
    verified_by = _string_or_none(verification.get('verified_by'))
    verification_sources = _verification_sources_json(verification.get('verified_against'))
    verified = 1 if verified_date else 0

    return (
        _authors_json(meta.get('authors')),
        _int_or_none(meta.get('year')),
        _string_or_none(meta.get('venue')),
        _string_or_none(meta.get('type')),
        _string_or_none(meta.get('doi')),
        _string_or_none(meta.get('arxiv_id')),
        _string_or_none(meta.get('pubmed_pmid')),
        _string_or_none(meta.get('bibtex_key')),
        verified,
        verified_by,
        verified_date,
        verification_sources,
        _string_or_none(meta.get('url')),
    )


def is_indexed_path(rel: Path, content_roots: set[str]) -> bool:
    """Whether ingest reads the markdown file at this vault-relative path
    (before its symlink checks): not a README, not a root support doc, under
    a configured content root, outside the hidden and excluded dirs."""
    if not rel.parts:
        return False
    if rel.name.casefold() == 'readme.md':
        return False
    if len(rel.parts) == 1:
        if rel.name.casefold() in ROOT_SUPPORT_DOCS:
            return False
    elif rel.parts[0].casefold() not in content_roots:
        return False
    return not any(part in SKIP_DIRS for part in rel.parts)


def ingested_head_path(db_path: str) -> Path:
    """Where ingest records the HEAD it indexed, beside the index file."""
    return Path(db_path).with_name(Path(db_path).name + '.ingested-head')


def reindex_lock_path(db_path: str) -> Path:
    """The lock file that serializes rebuilds of one index (#928)."""
    return Path(db_path).with_name(Path(db_path).name + '.lock')


class ReindexLockTimeout(Exception):
    """The reindex lock stayed with another holder for the whole wait."""


class _LockState:
    """One per index path: the in-process lock, the nesting depth, the flock fd."""

    def __init__(self) -> None:
        self.rlock = threading.RLock()
        self.depth = 0
        self.fd: int | None = None


_lock_states: dict[str, _LockState] = {}
_lock_states_guard = threading.Lock()
_unserialized_warned = False


def _warn_unserialized(reason: str) -> None:
    global _unserialized_warned
    if not _unserialized_warned:
        _unserialized_warned = True
        print(
            f'Warning: cannot take the index rebuild lock ({reason}); rebuilds of '
            f'this index are not serialized, so two at once can fail.',
            file=sys.stderr,
        )


def _take_flock(db_path: str, timeout: 'float | None') -> 'int | None':
    """Open `<db>.lock` and take an exclusive flock, polling up to `timeout`
    seconds (forever when None). Returns the descriptor, or None when the
    platform or filesystem cannot lock (warned once)."""
    import time
    try:
        import fcntl
    except ImportError:
        _warn_unserialized('no fcntl on this platform')
        return None
    fd = None
    try:
        fd = os.open(reindex_lock_path(db_path), os.O_RDWR | os.O_CREAT, 0o644)
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                if deadline is not None and time.monotonic() >= deadline:
                    os.close(fd)
                    fd = None
                    raise ReindexLockTimeout(str(reindex_lock_path(db_path)))
                time.sleep(0.05)
    except OSError as e:
        _warn_unserialized(str(e))
        if fd is not None:
            os.close(fd)
        return None


@contextlib.contextmanager
def reindex_lock(db_path: str, timeout: 'float | None' = None):
    """Hold an exclusive advisory lock on `<db>.lock` for a whole rebuild.

    A rebuild holds SQLite's write lock from start to finish, longer than the
    busy timeout, so a second one would fail as "locked". It blocks here
    instead until the first finishes; the kernel drops the lock when the
    holder dies, so a killed ingest cannot leave it held. The lock file is
    separate from the database because recovery from a corrupt index puts a
    new database file in its place.

    Re-entrant within a process (a per-path depth count behind an RLock, so
    threads exclude each other too): flock on a second descriptor of one
    file would otherwise deadlock against the caller's own hold.

    `timeout` seconds bounds the wait (ReindexLockTimeout); None waits
    forever. Where flock is unavailable (Windows) or refused (read-only
    `.schist`, a group-shared vault without write access, some network
    filesystems) the rebuild runs unserialized, with a one-time warning.
    """
    import time
    key = os.path.realpath(db_path)  # two spellings of one file share a state
    with _lock_states_guard:
        state = _lock_states.setdefault(key, _LockState())
    start = time.monotonic()
    if not state.rlock.acquire(timeout=-1 if timeout is None else timeout):
        raise ReindexLockTimeout(key)
    try:
        if state.depth == 0:
            left = None if timeout is None else max(0.0, timeout - (time.monotonic() - start))
            state.fd = _take_flock(db_path, left)
        state.depth += 1
        try:
            yield
        finally:
            state.depth -= 1
            if state.depth == 0 and state.fd is not None:
                os.close(state.fd)  # closing the descriptor releases the lock
                state.fd = None
    finally:
        state.rlock.release()


# SQLite primary result codes. sqlite3 raises OperationalError, a subclass of
# DatabaseError, for locks, a full disk, and I/O errors, so the class of an
# exception does not say whether the file itself is damaged.
_SQLITE_ERROR = 1
_SQLITE_CORRUPT = 11
_SQLITE_NOTADB = 26


def _result_code(exc: BaseException) -> 'int | None':
    code = getattr(exc, 'sqlite_errorcode', None)
    return None if code is None else code & 0xFF  # drop the extended part


def _is_corruption(exc: BaseException) -> bool:
    """True when SQLite says the file is damaged or is not a database."""
    code = _result_code(exc)
    if code in (_SQLITE_CORRUPT, _SQLITE_NOTADB):
        return True
    # FTS5 reports a damaged configuration table as a generic error, and no
    # DROP can remove that table.
    return code == _SQLITE_ERROR and 'invalid fts5 file format' in str(exc)


def _index_is_corrupt(db_path: str) -> bool:
    """A second, read-only look before the file is replaced: true only if
    integrity_check reports damage or fails with a corruption result.
    quick_check would not do: it does not compare an index with its table."""
    try:
        conn = sqlite3.connect(
            Path(db_path).resolve().as_uri() + '?mode=ro', uri=True, timeout=5
        )
        conn.text_factory = lambda b: b.decode('utf-8', 'replace')
        try:
            rows = conn.execute('PRAGMA integrity_check').fetchall()
        finally:
            conn.close()
    except UnicodeDecodeError:
        return True  # see _DB_ERRORS
    except sqlite3.DatabaseError as e:
        return _is_corruption(e)
    return rows != [('ok',)]


class _DamagedSideTable(sqlite3.DatabaseError):
    """integrity_check reported damage in a table that rebuilds keep."""

    sqlite_errorcode = _SQLITE_CORRUPT


# sqlite3 raises UnicodeDecodeError in place of its own error when the message
# quotes damaged bytes of the file.
_DB_ERRORS = (sqlite3.Error, UnicodeDecodeError)


def _is_unreadable(exc: BaseException) -> bool:
    """True for a failure that reading a damaged file again cannot get past. A
    lock, a full disk, or an I/O error may pass, so it is not one of these."""
    return (isinstance(exc, UnicodeDecodeError) or _is_corruption(exc)
            or _result_code(exc) == _SQLITE_ERROR)


class IndexRecoveryError(sqlite3.DatabaseError):
    """The index is corrupt and replacing it failed."""


def _remove_db(db_path: str) -> None:
    for suffix in ('', '-wal', '-shm', '-journal'):
        Path(db_path + suffix).unlink(missing_ok=True)


def _keep_copy(db_path: str) -> str:
    """Give a corrupt index, and any -wal or -journal that still holds data, a
    second name, and return it. The index stays where it is."""
    # The random part keeps two recoveries in one second from sharing a name.
    kept = f"{db_path}.bak.{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"
    for suffix in ('-wal', '-journal', ''):
        source = db_path + suffix
        if suffix and not (os.path.exists(source) and os.path.getsize(source)):
            continue
        try:
            os.link(source, kept + suffix)
        except OSError:  # no hard links on this file system
            try:
                shutil.copy2(source, kept + suffix)
            except OSError:
                _remove_db(kept)
                raise
    return kept


def _fold_wal(db_path: str) -> None:
    """Move what the -wal holds into the index file, so that the file is whole
    on its own when the -wal is removed. Raises if another connection still
    needs the -wal. A file too damaged for this keeps its -wal beside the copy."""
    conn = sqlite3.connect(db_path)
    try:
        busy = conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0]
    except _DB_ERRORS as e:
        if not _is_unreadable(e):
            raise
        return
    finally:
        conn.close()
    if busy:
        raise sqlite3.OperationalError('the index is in use (database is locked)')


def _recover_aliases(old: str, db_path: str) -> 'tuple[int, Exception | None]':
    """Copy concept aliases, which only the index holds, out of a corrupt one.
    Returns how many the new index has, and the error if some could not be read.
    Aliases whose concepts are gone and self-references are left behind, as
    ingest prunes them."""
    cols = 'duplicate_slug, canonical_slug, reason, created_by, created_at'
    rows, failed = [], None
    # A connection of its own, not ATTACH, which reports an I/O error with the
    # same generic code as a damaged file.
    source = sqlite3.connect(old)
    source.text_factory = lambda b: b.decode('utf-8', 'replace')
    try:
        # A scan stops at a damaged page; one from each end gets the rows on
        # both sides of it. One row per query: sqlite3 reads a row ahead and
        # would drop the last one before the damage.
        for order, past, rowid in (('ASC', '>', -2**63), ('DESC', '<', 2**63 - 1)):
            # NOT INDEXED: an index on the table may be the damaged part.
            one = (f'SELECT rowid, {cols} FROM concept_aliases NOT INDEXED '
                   f'WHERE rowid {past} ? ORDER BY rowid {order} LIMIT 1')
            try:
                while row := source.execute(one, (rowid,)).fetchone():
                    # A damaged b-tree can answer a seek with an earlier row,
                    # which would be asked for again without end.
                    if not (row[0] > rowid if past == '>' else row[0] < rowid):
                        failed = sqlite3.DatabaseError('rows are out of order')
                        break
                    rowid, *values = row
                    rows.append(values)
            except _DB_ERRORS as e:
                if not _is_unreadable(e):
                    raise
                failed = e
    finally:
        source.close()
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            for row in rows:
                conn.execute(
                    f'INSERT OR IGNORE INTO concept_aliases ({cols}) '
                    'SELECT ?1, ?2, ?3, ?4, ?5 WHERE ?1 != ?2 '
                    'AND ?1 IN (SELECT slug FROM concepts) '
                    'AND ?2 IN (SELECT slug FROM concepts)', row
                )
        count = conn.execute('SELECT count(*) FROM concept_aliases').fetchone()[0]
    finally:
        conn.close()
    return count, failed


def _replace_corrupt_index(vault_path: str, db_path: str) -> None:
    """Build a new index beside the corrupt one, then rename it over the old
    one, which is kept under a second name. The index path always holds one of
    the two, so a failed or killed recovery is simply run again."""
    real = os.path.realpath(db_path)  # SQLite puts the -wal beside the target
    for stale in glob.glob(glob.escape(real) + '.rebuild*'):  # from killed runs
        with contextlib.suppress(OSError):
            if time.time() - os.path.getmtime(stale) > 3600:
                os.unlink(stale)
    # A name of its own: the lock may be unavailable.
    new = f'{real}.rebuild-{uuid.uuid4().hex}'
    seen = os.stat(real)
    try:
        head = _ingest_file(vault_path, new)
        aliases, alias_error = _recover_aliases(real, new)
        if os.path.exists(new + '-wal') and os.path.getsize(new + '-wal'):
            raise OSError(f'{new} was not checkpointed')
        _fold_wal(real)
        os.chmod(new, stat.S_IMODE(seen.st_mode))
        replaced_meanwhile = not os.path.samestat(seen, os.stat(real))
        if not replaced_meanwhile:
            kept = _keep_copy(real)
            print(f'Warning: the corrupt index is kept at {kept}', file=sys.stderr)
            # SQLite would apply these to the next file at this path. A reader
            # of the old file keeps its own handles on them.
            for suffix in ('-wal', '-shm', '-journal'):
                Path(real + suffix).unlink(missing_ok=True)
            os.replace(new, real)
    finally:
        _remove_db(new)
    if replaced_meanwhile:  # by another recovery: rebuild its index as usual
        _ingest_locked(vault_path, db_path)
        return
    _record_ingested_head(db_path, head)
    print(f'Warning: the index was rebuilt with {aliases} concept aliases. If any '
          f'are missing, they may still be in {kept}', file=sys.stderr)
    if alias_error is not None:
        print(f'Warning: some concept aliases could not be read and are only in '
              f'{kept}: {alias_error}', file=sys.stderr)


def ingest(vault_path: str, db_path: str, serialize: bool = True):
    """Rebuild the index. A file that SQLite reports as corrupt or as not a
    database would fail every later rebuild too, so it is replaced."""
    # One rebuild of this index at a time (#928). serialize=False is the
    # caller's fallback after a bounded wait on a stuck holder timed out.
    with reindex_lock(db_path) if serialize else contextlib.nullcontext():
        try:
            _ingest_locked(vault_path, db_path)
        except _DB_ERRORS as e:
            damaged = isinstance(e, UnicodeDecodeError) or _is_corruption(e)
            if not (damaged and _index_is_corrupt(db_path)):
                raise
            print(f'Warning: the index is corrupt ({e}); rebuilding it.',
                  file=sys.stderr)
            try:
                _replace_corrupt_index(vault_path, db_path)
            except (sqlite3.Error, OSError) as failure:
                raise IndexRecoveryError(
                    f'the index is corrupt and could not be replaced: {failure}'
                ) from failure


def _ingest_locked(vault_path: str, db_path: str):
    _record_ingested_head(db_path, _ingest_file(vault_path, db_path))


def _ingest_file(vault_path: str, db_path: str) -> str:
    """Ingest into `db_path` and return the HEAD that was indexed."""
    vault = Path(vault_path).resolve()
    schema_path = Path(__file__).parent / 'schema.sql'
    # Read before the scan: a commit that lands mid-ingest then leaves the
    # stamp behind HEAD (a warning), never ahead of the index.
    try:
        # A standalone copy of this file (the post-commit hook can run one)
        # has no package to import from; it records no HEAD, and
        # _record_ingested_head then removes any earlier stamp, so a stamp
        # is never older than the index beside it.
        from .git_ops import vault_head
        head = vault_head(str(vault))
    except ImportError:
        head = ''

    conn = sqlite3.connect(db_path)
    try:
        _ingest_into(conn, vault, schema_path)
    finally:
        conn.close()
    return head


def _record_ingested_head(db_path: str, head: str) -> None:
    """Replace the stamp in one step (the viewer's build stamps work the same
    way); no stamp for a vault with no HEAD to record. Best effort: a stamp
    that cannot be written only means `schist build` stays silent."""
    stamp = ingested_head_path(db_path)
    tmp = None
    try:
        if not head:
            stamp.unlink(missing_ok=True)
            return
        with tempfile.NamedTemporaryFile(mode='w', encoding='ascii', dir=stamp.parent,
                                         prefix='.ingested-head-', delete=False) as stream:
            tmp = Path(stream.name)
            stream.write(head + '\n')
        os.replace(tmp, stamp)
    except OSError:
        pass  # Advisory only. Strict builds independently compare the exported content.
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def _ingest_into(conn: sqlite3.Connection, vault: Path, schema_path: Path) -> int:
    """Run the actual ingest against an open connection.

    The schema DDL, every row and the version stamp are ONE transaction, so
    a reader sees the previous index until the commit and the new one after
    it, never the emptied tables in between: those answer every query with
    zero rows and no error, which reads as "nothing matches". A failure or a
    SIGKILL rolls back to the previous index the same way.
    """
    # WAL lets the MCP server keep reading while ingest rebuilds the tables;
    # rollback-journal mode holds an EXCLUSIVE lock through the DDL phase and
    # concurrent readers fail with SQLITE_BUSY. But WAL is unsafe when the
    # vault lives on a network filesystem — SQLite requires all processes
    # using a WAL DB to be on the same host, and HPC spokes (e.g. orcd) may
    # serve the vault over NFS/Lustre to login and compute nodes at once.
    # SCHIST_NO_WAL=1 keeps the pre-#254 rollback-journal behavior there.
    # journal_mode requires autocommit, which holds here (fresh connection,
    # no open transaction). See #254.
    mode = 'DELETE' if env_flag('SCHIST_NO_WAL') else 'WAL'
    conn.execute(f'PRAGMA journal_mode={mode}')
    # Keep changed pages in memory (about the size of the index) until the
    # commit. A rollback-journal writer that spills its page cache takes the
    # EXCLUSIVE lock at that moment and blocks readers for the rest of the
    # ingest; a WAL writer writes and rereads the same pages, which is slow
    # when the vault is on a network filesystem.
    conn.execute('PRAGMA cache_spill = OFF')

    # schema.sql has non-ASCII text; the locale codec fails under LC_ALL=C (#962).
    # executescript commits any open transaction before it runs, so BEGIN has
    # to be part of the script. IMMEDIATE takes the write lock up front: a
    # second writer then fails here as "locked", before any work is done.
    # The explicit transaction also matters to the per-file SAVEPOINTs below:
    # in autocommit mode each RELEASE would COMMIT instead of nesting.
    conn.executescript('BEGIN IMMEDIATE;\n' + schema_path.read_text(encoding='utf-8'))

    doc_count = 0
    edge_count = 0
    # WARN-skipped files (surfaced in the summary line). WARNs themselves go
    # to STDERR: every agent-driven ingest channel discards stdout
    # (triggerIngestion spawns with stdio "ignore", runIngestSync pipes only
    # stderr, the post-commit hook's stdout is dropped by git-writer), so a
    # stdout-only WARN vanishes without trace.
    skipped_count = 0

    # Slug -> best (axis tier, stem agreement) pair claimed by a REAL concept
    # definition this run; see _concept_axis_rank for the tiers and the loop for
    # the stem component. Compared as a tuple, so the axis dominates and the
    # filename only breaks ties WITHIN a tier.
    # The concept UPSERT (below) overwrites placeholder stub rows to fix
    # #468, but it must not let a second is_concept file silently clobber a
    # MORE AUTHORITATIVE one: is_concept is true for any `concept:`-keyed file
    # anywhere, not just under concepts/. #470 resolved that by arrival order,
    # which is wrong whenever a claimant sorts before the axis it is competing
    # with (see _concept_axis_rank). A definition is replaced only by a
    # STRICTLY better rank, so within one tier the first still wins and #470's
    # duplicate-definition behavior is unchanged; placeholders always yield.
    concept_slug_rank: dict = {}

    # rglob('*.md') follows symlinks — a *.md FILE symlink is yielded on
    # every Python version, and on 3.12 patch releases predating the glob
    # reimplementation backport rglob also RECURSES INTO symlinked
    # directories (project floor is >=3.12, any patch) — so anything whose
    # real path escapes the vault would be indexed (#342). is_symlink()
    # alone can't catch the symlinked-dir case (files inside it are not
    # themselves symlinks), hence the containment check on the resolved
    # path.
    vault_real = vault.resolve()
    content_roots = _configured_content_roots(vault)

    for md_file in sorted(vault.rglob('*.md')):
        rel = md_file.relative_to(vault)
        if not is_indexed_path(rel, content_roots):
            continue

        try:
            resolved = md_file.resolve()
        except (OSError, RuntimeError) as e:
            # resolve() raises RuntimeError (not OSError) on a symlink LOOP on
            # Python <=3.12 — the project floor — so both must be caught, else
            # one looping .md symlink crashes the whole ingest (#342 follow-up).
            print(f'  WARN: skipping {rel} — unresolvable path: {e}', file=sys.stderr)
            skipped_count += 1
            continue
        if not resolved.is_relative_to(vault_real):
            print(f'  WARN: skipping {rel} — resolves outside the vault (symlink)', file=sys.stderr)
            skipped_count += 1
            continue
        # The SKIP_DIRS filter above checks the symlink's OWN path, so a
        # symlink like notes/leak.md -> ../.git/config would pass both it and
        # the containment check while exposing excluded content (e.g. remote
        # URLs with credentials) to the index — re-check the RESOLVED path.
        if link_reaches_skipped_dir(rel, resolved.relative_to(vault_real)):
            print(f'  WARN: skipping {rel} — resolves into an excluded directory (symlink)', file=sys.stderr)
            skipped_count += 1
            continue

        # One SAVEPOINT per file (#351): any exception past this point —
        # read, YAML parse, type-guarding, sqlite binding, paper/concept/
        # edge processing — rolls back just this file's writes and the loop
        # moves on. Previously only the read+parse phase was guarded, so an
        # INSERT-phase exception rolled back the whole rebuild: one bad note
        # = a vault-wide outage (#296 family).
        conn.execute('SAVEPOINT file_sp')
        try:
            raw_text = md_file.read_text(encoding='utf-8')
            patched_text = patch_frontmatter_flow_hashtags(raw_text)
            post = frontmatter.loads(patched_text)
            if (
                _TOML_FENCE_RE.match(patched_text.strip())
                and frontmatter.detect_format(patched_text.strip(), frontmatter.handlers) is None
            ):
                # python-frontmatter parses the stripped text, so detect on
                # that (post.handler is detected on the unstripped text and
                # is None for a block led by whitespace that was read fine).
                # No handler covers the leading `+++` block, so its `scope`
                # (and every other key) was dropped and the note would be
                # filed under its directory's wider default. Fail closed, as
                # for an invalid block.
                raise TomlDecodeError(
                    'no frontmatter handler covers the leading +++ block, so '
                    'its keys were not read'
                )
            meta = post.metadata
            # docs.body and the connections come from one text,
            # connection_body, not python-frontmatter's post.content: its
            # strip() would turn an indented first line (a code block) into
            # a heading, and the viewer renders docs.body, so it must show
            # the lines the edges were read from.
            body = connection_body(patched_text)

            # Per-file edge counter, folded into the total only after RELEASE —
            # a rolled-back file must not inflate the printed count. Concepts
            # are counted authoritatively after the loop (SELECT count) so the
            # tally can't drift with file-processing order (#486, #492).
            file_edges = 0

            # Frontmatter reads (here and in paper_metadata_from_frontmatter) must
            # stay literal meta.get('<field>') / verification.get('<field>')
            # expressions in THIS file — cli/tests/test_frontmatter_contract.py
            # scans this source to pin the read set to
            # schema/frontmatter-contract.json, and indirect or variable-key reads
            # evade that check. Update the contract when adding a field here.

            # Normalize tags: strip # prefix
            raw_tags = meta.get('tags', [])
            if isinstance(raw_tags, list):
                tags = [
                    tag
                    for t in raw_tags
                    if isinstance(t, str) and (tag := _normalize_tag(t))
                ]
            else:
                tags = []

            tags_json = json.dumps(tags) if tags else None

            # Concepts from frontmatter
            raw_concepts = meta.get('concepts', [])
            if isinstance(raw_concepts, list):
                concepts = [
                    _normalize_concept_slug(c)
                    for c in raw_concepts
                    if isinstance(c, str) and c.strip()
                ]
            else:
                concepts = []
            concepts_json = json.dumps(concepts) if concepts else None

            # Scope: explicit frontmatter > directory path > 'global'
            raw_scope = meta.get('scope')
            if isinstance(raw_scope, str) and raw_scope:
                scope = raw_scope
            elif len(rel.parts) > 1:
                scope = rel.parent.as_posix()
            else:
                scope = 'global'

            # Source: from frontmatter, defaults to None
            raw_source = meta.get('source')
            source = raw_source if raw_source in {"human", "agent"} else None

            # Confidence: from frontmatter, validated against enum.
            # NULL when not declared — distinguishes "agent didn't say" from
            # "agent said medium" (don't default to medium here, see issue #69).
            raw_confidence = meta.get('confidence')
            confidence = raw_confidence if raw_confidence in {"low", "medium", "high"} else None
            raw_file_ref = meta.get('file_ref')
            file_ref = raw_file_ref if isinstance(raw_file_ref, str) and raw_file_ref else None

            doc_id = str(rel)

            # Determine if this is a concept file (in concepts/ dir or has
            # 'concept' key). Case-folded to match the write guards (add/link,
            # #454/#472) and `schema --validate`: on a case-insensitive
            # filesystem `Concepts/` IS the reserved axis, and a byte-exact
            # test here made the indexer store as a plain document exactly the
            # files the validator reports as malformed concepts.
            is_concept = 'concept' in meta or (
                rel.parts[0].casefold() == 'concepts'
                if len(rel.parts) > 1 else False
            )

            # Title: explicit title > topic > concept key > derive from filename.
            # Each candidate must be a NON-EMPTY STRING to be picked: a truthy
            # non-string (title: [a, b], title: {k: v}) previously flowed into the
            # docs INSERT and aborted the ENTIRE rebuild with a sqlite3 binding
            # error — one bad note must never take down the index (#296 family) —
            # while title: 42 landed with native affinity like the status case
            # (#278). Non-string candidates fall through the chain instead.
            title = next(
                (
                    v
                    for v in (meta.get('title'), meta.get('topic'), meta.get('concept'))
                    if isinstance(v, str) and v
                ),
                title_from_filename(rel.name),
            )

            # Status: type-guard like every other scalar field above. A non-string
            # value (status: 42, status: true, status: [draft]) would otherwise be
            # stored with SQLite's native affinity, so `WHERE status = 'draft'`
            # silently misses it and TS readers treating status as string break.
            # (#278; distinct from #276 which validates the string against
            # config.statuses in create_note.)
            raw_status = meta.get('status')
            status = raw_status if isinstance(raw_status, str) else None

            # Insert into docs
            date_val = meta.get('date')
            if date_val is not None:
                date_val = str(date_val)
            conn.execute(
                'INSERT INTO docs (id, title, date, status, tags, concepts, body, scope, source, confidence, file_ref) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (doc_id, title, date_val, status, tags_json, concepts_json, body, scope, source, confidence, file_ref),
            )

            paper_row = paper_metadata_from_frontmatter(meta, rel)
            if paper_row is not None:
                conn.execute(
                    """
                    INSERT INTO paper_metadata (
                        doc_id, authors, year, venue, paper_type, doi, arxiv_id,
                        pubmed_pmid, bibtex_key, verified, verified_by,
                        verified_date, verification_sources, url
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (doc_id, *paper_row),
                )

            # Insert concept record if this is a concept file
            slug = ''
            if is_concept:
                raw_slug = meta.get('concept', rel.stem)
                slug = _normalize_concept_slug(
                    raw_slug if isinstance(raw_slug, str) else rel.stem
                )
                # `concept: ""` (or all-whitespace) normalizes to "" and used to
                # land a slug-"" row in the concepts table, poison that doc's
                # `concepts` array, and — because "" was recorded as claimed —
                # silently drop every LATER blank-key file too (#482). The
                # `isinstance(str)` fallback above cannot catch it: "" IS a str,
                # so `rel.stem` is never reached. What to do depends on why the
                # file counts as a concept at all.
                if not slug and _concept_axis_rank(rel) < CONCEPT_AXIS_NONE:
                    # It lives ON the concept axis, so the directory already
                    # declares it a concept — fall back to the stem exactly as a
                    # file carrying no `concept:` key would. Refusing here would
                    # drop a real concept out of the graph over a blank field.
                    slug = _normalize_concept_slug(rel.stem)
                if not slug:
                    # Off-axis with a blank key, or on-axis with a stem that
                    # yields nothing either: the only thing marking this a
                    # concept was the empty key, so there is no name to give it.
                    # Skip rather than invent one, and say so on stderr — the
                    # channel the agent-driven ingest paths actually surface.
                    print(
                        f'  WARN: {rel} — `concept:` is empty and no slug can be '
                        f'derived from the filename; not indexed as a concept',
                        file=sys.stderr,
                    )
                    is_concept = False

            if is_concept:
                desc = body.split('\n\n')[0].strip() if body else None
                concept_tags = json.dumps(tags) if tags else None
                # Second component: does the FILENAME agree with the slug? A
                # `concept:` key that disagrees with its own stem is a squatter
                # — `concepts/aaa.md` carrying `concept: zzz` claimed `zzz` and
                # blocked canonical `concepts/zzz.md`, which sorts later (#479).
                # Both are tier 1, so the axis rank alone cannot separate them.
                # 0 = stem agrees (the shape add-concept/create_concept write,
                # and every file with no `concept:` key at all), 1 = mismatch.
                stem_rank = 0 if slug == _normalize_concept_slug(rel.stem) else 1
                axis_rank = (_concept_axis_rank(rel), stem_rank)
                prior_rank = concept_slug_rank.get(slug)
                if prior_rank is not None and prior_rank <= axis_rank:
                    # An equally- or more-authoritative definition already
                    # claimed this slug — keep it (first-definition-wins within
                    # a rank, matching pre-#470 behavior) instead of clobbering
                    # it with a later duplicate is_concept file. Only a
                    # strictly better rank takes the slug back.
                    pass
                else:
                    concept_slug_rank[slug] = axis_rank
                    conn.execute(
                        """
                        INSERT INTO concepts (slug, title, description, tags)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(slug) DO UPDATE SET
                            title = excluded.title,
                            description = excluded.description,
                            tags = excluded.tags
                        """,
                        (slug, title, desc, concept_tags),
                    )
            # Also insert concepts referenced in frontmatter
            for c in concepts:
                conn.execute(
                    'INSERT OR IGNORE INTO concepts (slug, title) VALUES (?, ?)',
                    (c, c.replace('-', ' ').title()),
                )
                if not is_concept:
                    result = conn.execute(
                        'INSERT OR IGNORE INTO edges (source, target, type, context) VALUES (?, ?, ?, ?)',
                        (doc_id, c, 'references', None),
                    )
                    file_edges += result.rowcount

            # Parse and insert edges
            for edge in parse_connections(body):
                result = conn.execute(
                    'INSERT OR IGNORE INTO edges (source, target, type, context) VALUES (?, ?, ?, ?)',
                    (doc_id, edge['target'], edge['type'], edge['context']),
                )
                file_edges += result.rowcount

            conn.execute('RELEASE SAVEPOINT file_sp')
            doc_count += 1
            edge_count += file_edges
        except Exception as e:
            # Only CONTENT-shaped failures may be skipped per-file: bad
            # YAML, invalid UTF-8 (#296 — a single corrupt note must never
            # leave the vault in a permanent read outage), type/binding
            # errors (ValueError/OverflowError/InterfaceError), constraint
            # violations (IntegrityError), and unsupported-type binds
            # (ProgrammingError on 3.12+, InterfaceError historically).
            # ENVIRONMENTAL DB failures (disk full, I/O error, corruption —
            # OperationalError and the rest of the DatabaseError family)
            # must fail LOUD instead: WARN-skipping them would stamp a
            # mostly-empty index as complete (user_version set), and
            # readers would serve that truncation as authoritative long
            # after the disk recovers. Re-raising rolls back to the previous
            # index. This also keeps SQLITE_FULL/IOERR-class errors — whose
            # automatic rollback can destroy the savepoint — away from the
            # ROLLBACK below.
            if isinstance(e, sqlite3.DatabaseError) and not isinstance(
                e, (sqlite3.IntegrityError, sqlite3.ProgrammingError)
            ):
                raise
            try:
                conn.execute('ROLLBACK TO SAVEPOINT file_sp')
                conn.execute('RELEASE SAVEPOINT file_sp')
            except sqlite3.Error:
                # The failure already destroyed the savepoint (automatic
                # rollback). The transaction is gone; propagate the ORIGINAL
                # error — not the cleanup's.
                raise e
            if isinstance(e, UnicodeDecodeError):
                print(f'  WARN: skipping {rel} — invalid UTF-8: {e}', file=sys.stderr)
            elif isinstance(e, TomlDecodeError):
                # Fail closed, as invalid YAML does: indexing the body with
                # empty metadata would drop a `scope` the author declared and
                # file the note under its directory's wider default.
                print(
                    f'  WARN: skipping {rel} — the TOML frontmatter could not '
                    f'be parsed, so the note was not indexed: {e}',
                    file=sys.stderr,
                )
            else:
                print(f'  WARN: skipping {rel} — {type(e).__name__}: {e}', file=sys.stderr)
            skipped_count += 1
            continue

    conn.execute(
        """
        DELETE FROM concept_aliases
        WHERE duplicate_slug NOT IN (SELECT slug FROM concepts)
           OR canonical_slug NOT IN (SELECT slug FROM concepts)
        """
    )
    # Self-referential rows are semantically void and would loop any resolver.
    # New MCP writes reject them (#490/#495); this sweeps rows stored by
    # pre-#489 servers, mirroring the orphan prune above.
    conn.execute(
        "DELETE FROM concept_aliases WHERE duplicate_slug = canonical_slug"
    )
    # concept_aliases is the one table the DROPs above leave in place, so damage
    # to it or its index would otherwise outlive every rebuild.
    if conn.execute('PRAGMA integrity_check(concept_aliases)').fetchall() != [('ok',)]:
        raise _DamagedSideTable('concept_aliases fails integrity_check')
    # user_version lives in the DB header and is transactional, so the
    # completion marker lands atomically with the data commit (#244). The
    # stamped value is the index schema version (schema/index-contract.json;
    # bumped only on DDL changes to schema.sql) — readers that find a
    # different non-zero version force a rebuild, which IS the migration
    # path (#130 D3). PRAGMA takes no bound parameters; the :d format spec
    # guarantees an int lands in the statement.
    conn.execute(f'PRAGMA user_version = {INDEX_SCHEMA_VERSION:d}')
    conn.commit()
    # Authoritative concept tally: the concepts table is DROP/CREATEd every run
    # and ends holding exactly the distinct slugs this ingest produced (concept
    # definitions + first-seen frontmatter references). Counting the table
    # directly is immune to file-processing order — the per-file accumulator
    # double-counted in BOTH orderings (definition-before-reference #486,
    # stub-before-definition #492), because the INSERT OR IGNORE / ON CONFLICT
    # dedup that collapses duplicates happens in the table, not in the loop.
    concept_count = conn.execute('SELECT count(*) FROM concepts').fetchone()[0]
    summary = f'Ingested: {doc_count} docs, {concept_count} concepts, {edge_count} edges'
    if skipped_count:
        summary += f' ({skipped_count} skipped)'
    print(summary)
    return skipped_count


def main() -> None:
    from ._stdio import escape_unencodable_output
    escape_unencodable_output()
    parser = argparse.ArgumentParser(description='Ingest markdown vault into SQLite')
    parser.add_argument('--vault', required=True, help='Path to vault root')
    parser.add_argument('--db', required=True, help='Path to SQLite database')
    args = parser.parse_args()
    # A broken install or an unreadable schema config is operator-actionable,
    # and this is the shape every other error path in the CLI uses. The MCP
    # server spawns this console script (tools.ts) and surfaces its stderr, so
    # a traceback here reached an agent as an internal crash (#603).
    try:
        ingest(args.vault, args.db)
    except SchemaConfigError as e:
        print(f'Error: {e}', file=sys.stderr)
        sys.exit(1)
    except sqlite3.DatabaseError as e:
        # The MCP reader looks for "database is locked" in this line.
        # A corrupt index that could not be replaced is no previous index to keep.
        kept = '' if isinstance(e, IndexRecoveryError) else ', previous index kept'
        print(f'Error: index rebuild failed{kept}: {e}', file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
