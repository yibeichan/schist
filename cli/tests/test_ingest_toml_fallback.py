# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""A note whose `+++` TOML frontmatter does not parse is skipped, as one with
invalid YAML is (#968). Indexing it with empty metadata would drop a `scope`
the block declared and file the note under its directory's wider default.

python-frontmatter reads `+++` blocks only when the `toml` package is
installed (the cli `test` extra), so the cases skip without it.
"""
import sqlite3
from pathlib import Path

import pytest

pytest.importorskip("toml")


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
