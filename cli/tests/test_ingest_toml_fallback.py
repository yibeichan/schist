# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""A note whose `+++` TOML frontmatter does not parse is skipped, as one with
invalid YAML is (#968). Indexing it with empty metadata would drop a `scope`
the block declared and file the note under its directory's wider default.

Ingest reads `+++` blocks with tomllib through its own python-frontmatter
handler, so the result does not depend on the optional `toml` package (#990).
If no handler reads a leading `+++` block, the note is skipped, not indexed.
"""
import subprocess
import sys
import sqlite3
from pathlib import Path

import pytest


def _ingest(tmp_path: Path, files: dict[str, str]):
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    for rel, text in files.items():
        f = vault / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(text.encode("utf-8"))
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    ingest(str(vault), str(db))
    return sqlite3.connect(db)


def test_invalid_toml_block_skips_the_note(tmp_path, capsys):
    text = "+++\n## Connections\n- extends: hidden\n+++\n## Connections\n- extends: shown\n"
    conn = _ingest(tmp_path, {"notes/2026-06-08-case.md": text})
    try:
        assert conn.execute("SELECT count(*) FROM docs").fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM edges").fetchone() == (0,)
    finally:
        conn.close()
    err = capsys.readouterr().err
    assert "skipping notes/2026-06-08-case.md" in err
    assert "TOML frontmatter could not be parsed" in err
    assert "note was not indexed" in err


def test_invalid_block_declaring_a_scope_is_not_indexed_anywhere(tmp_path):
    bad = '+++\nscope = "private-lab"\nbad line here\n+++\n# secret\n'
    good = '+++\nscope = "private-lab"\n+++\n# secret\n'
    conn = _ingest(tmp_path, {
        "notes/2026-06-08-bad.md": bad,
        "notes/2026-06-08-good.md": good,
    })
    try:
        rows = conn.execute("SELECT id, scope FROM docs ORDER BY id").fetchall()
    finally:
        conn.close()
    assert rows == [("notes/2026-06-08-good.md", "private-lab")]


def test_valid_toml_block_still_supplies_metadata(tmp_path):
    conn = _ingest(tmp_path, {
        "notes/2026-06-08-case.md": '+++\ntags = ["alpha"]\n+++\nbody\n',
    })
    try:
        (tags,) = conn.execute("SELECT tags FROM docs").fetchone()
    finally:
        conn.close()
    assert tags is not None and "alpha" in tags


def test_invalid_yaml_block_is_still_skipped(tmp_path, capsys):
    conn = _ingest(tmp_path, {"notes/2026-06-08-case.md": "---\na: [\n---\nbody\n"})
    try:
        assert conn.execute("SELECT count(*) FROM docs").fetchone() == (0,)
    finally:
        conn.close()
    assert "skipping" in capsys.readouterr().err


_NO_TOML_SCRIPT = """
import sys
sys.modules['toml'] = None  # the optional package is not installed
import frontmatter
assert frontmatter.default_handlers.TOMLHandler is None
from schist.ingest import ingest
ingest(sys.argv[1], sys.argv[1] + '/.schist/schist.db')
"""


def _ingest_without_toml_package(tmp_path: Path, files: dict[str, str]):
    """Ingest in a fresh interpreter where `import toml` fails, as on an
    install that does not have the `test` extra."""
    vault = tmp_path / "vault"
    for rel, text in files.items():
        f = vault / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(text.encode("utf-8"))
    (vault / ".schist").mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [sys.executable, "-c", _NO_TOML_SCRIPT, str(vault)],
        capture_output=True, text=True, check=True,
    )
    return sqlite3.connect(vault / ".schist" / "schist.db"), proc.stderr


def test_toml_block_is_read_without_the_toml_package(tmp_path):
    conn, _ = _ingest_without_toml_package(tmp_path, {
        "notes/2026-06-08-case.md":
            '+++\ntitle = "T"\nscope = "private-lab"\ntags = ["alpha"]\n+++\nbody\n',
    })
    try:
        row = conn.execute("SELECT scope, title, tags FROM docs").fetchone()
    finally:
        conn.close()
    assert row[0] == "private-lab"
    assert row[1] == "T"
    assert "alpha" in row[2]


def test_invalid_toml_block_is_skipped_without_the_toml_package(tmp_path):
    conn, err = _ingest_without_toml_package(tmp_path, {
        "notes/2026-06-08-case.md": '+++\nscope = "private-lab"\nbad line\n+++\nbody\n',
    })
    try:
        assert conn.execute("SELECT count(*) FROM docs").fetchone() == (0,)
    finally:
        conn.close()
    assert "TOML frontmatter could not be parsed" in err


def test_toml_dates_and_tables_do_not_break_ingest(tmp_path):
    conn = _ingest(tmp_path, {
        "notes/2026-06-08-case.md":
            '+++\ntitle = "T"\ndate = 2026-06-08\nscope = "team"\n[extra]\nk = 1\n+++\nbody\n',
    })
    try:
        rows = conn.execute("SELECT scope, title FROM docs").fetchall()
    finally:
        conn.close()
    assert rows == [("team", "T")]


def test_leading_toml_block_is_skipped_when_no_handler_reads_it(tmp_path, monkeypatch, capsys):
    """Defense in depth: if the handler registry lost the TOML handler, a
    leading `+++` block is not read, and the note must be skipped rather than
    indexed under its directory's default scope."""
    import frontmatter

    monkeypatch.setattr(frontmatter, "handlers", [
        h for h in frontmatter.handlers
        if not (h.START_DELIMITER or "").startswith("+")
    ])
    text = '+++\ntitle = "T"\nscope = "team"\n+++\nbody\n'
    conn = _ingest(tmp_path, {"notes/2026-06-08-case.md": text})
    try:
        assert conn.execute("SELECT count(*) FROM docs").fetchone() == (0,)
    finally:
        conn.close()
    assert "skipping notes/2026-06-08-case.md" in capsys.readouterr().err


@pytest.mark.parametrize("text", [
    "no frontmatter\n",
    "---\ntitle: Y\n---\nbody\n+++\nscope = \"x\"\n+++\n",
    "intro\n+++\nscope = \"x\"\n+++\n",
])
def test_notes_without_a_leading_toml_block_are_still_indexed(tmp_path, monkeypatch, text):
    import frontmatter

    monkeypatch.setattr(frontmatter, "handlers", [
        h for h in frontmatter.handlers
        if not (h.START_DELIMITER or "").startswith("+")
    ])
    conn = _ingest(tmp_path, {"notes/2026-06-08-case.md": text})
    try:
        (scope,) = conn.execute("SELECT scope FROM docs").fetchone()
    finally:
        conn.close()
    assert scope == "notes"


# Whitespace before the opening fence: python-frontmatter strips the text
# before it parses, so the block is read and its scope applies.
_LEADING_WS = {
    "blank line": "\n",
    "two blank lines": "\n\n",
    "two spaces": "  ",
    "tab": "\t",
    "no-break space": "\u00a0",
}
_LED_TEXT = '+++\ntitle = "T"\nscope = "private-lab"\n+++\nbody\n'


@pytest.mark.parametrize("lead", _LEADING_WS.values(), ids=_LEADING_WS.keys())
def test_toml_block_led_by_whitespace_keeps_its_scope(tmp_path, lead):
    conn = _ingest(tmp_path, {"notes/2026-06-08-case.md": lead + _LED_TEXT})
    try:
        rows = conn.execute("SELECT scope, title FROM docs").fetchall()
    finally:
        conn.close()
    assert rows == [("private-lab", "T")]


@pytest.mark.parametrize("lead", _LEADING_WS.values(), ids=_LEADING_WS.keys())
def test_toml_block_led_by_whitespace_keeps_its_scope_without_toml_package(tmp_path, lead):
    conn, err = _ingest_without_toml_package(
        tmp_path, {"notes/2026-06-08-case.md": lead + _LED_TEXT},
    )
    try:
        rows = conn.execute("SELECT scope, title FROM docs").fetchall()
    finally:
        conn.close()
    assert rows == [("private-lab", "T")]
    assert "skipping" not in err


def test_whitespace_led_toml_block_is_skipped_when_no_handler_covers_it(tmp_path, monkeypatch, capsys):
    import frontmatter

    monkeypatch.setattr(frontmatter, "handlers", [
        h for h in frontmatter.handlers
        if not (h.START_DELIMITER or "").startswith("+")
    ])
    conn = _ingest(tmp_path, {"notes/2026-06-08-case.md": "\n" + _LED_TEXT})
    try:
        assert conn.execute("SELECT count(*) FROM docs").fetchone() == (0,)
    finally:
        conn.close()
    assert "skipping" in capsys.readouterr().err


# ── #998: a BOM or an unclosed block must not widen a note's scope ──────────

BLOCKS = {
    "yaml": "---\nscope: private-lab\n---\nbody\n",
    "toml": '+++\nscope = "private-lab"\n+++\nbody\n',
    "json": '{\n"scope": "private-lab"\n}\nbody\n',
}


def _ingest_scopes(tmp_path: Path, text: str) -> dict[str, str]:
    conn = _ingest(tmp_path, {"notes/x.md": text})
    try:
        return dict(conn.execute("SELECT id, scope FROM docs"))
    finally:
        conn.close()


@pytest.mark.parametrize("lead", ["\ufeff", "\ufeff\n\n", "\ufeff  ", "\n\ufeff", "\ufeff\ufeff"])
@pytest.mark.parametrize("kind", BLOCKS)
def test_byte_order_mark_does_not_hide_the_block(tmp_path, kind, lead):
    scopes = _ingest_scopes(tmp_path, lead + BLOCKS[kind])

    assert scopes == {"notes/x.md": "private-lab"}


@pytest.mark.parametrize("text", [
    "---\nscope: private-lab\nbody\n",
    "---\ntitle: t\n  'scope' : private-lab\n",
    "---\nscope: private-lab\n--- x\nbody\n",
    "---\n{title: t, scope: private-lab}\n",
    '+++\nscope = "private-lab"\nbody\n',
    '+++\n"scope"="private-lab"\n',
    '{\n  "scope": "private-lab"\nbody\n',
    "\ufeff\n---\r\nscope: private-lab\r\nbody\r\n",
])
def test_unclosed_block_that_sets_scope_is_skipped(tmp_path, capsys, text):
    scopes = _ingest_scopes(tmp_path, text)

    assert scopes == {}
    assert "never closes" in capsys.readouterr().err


@pytest.mark.parametrize("text", [
    "---\n",
    "+++\n",
    "---\n\nText after a thematic break.\nNote: the scope of this is small.\n",
    "---\ntitle: t\nbody\n",
    "{\nnot frontmatter\n",
    "{braces} at the start\nscope: x\n",
    "Text first.\n\n---\nscope: x\n",
    "---\n---\n---\nscope: x\n",
])
def test_ordinary_markdown_is_still_indexed(tmp_path, text):
    scopes = _ingest_scopes(tmp_path, text)

    assert scopes == {"notes/x.md": "notes"}
