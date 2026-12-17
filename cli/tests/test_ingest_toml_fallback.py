# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""A note whose `+++` TOML frontmatter is invalid is indexed with empty
metadata and the text after the block as its body, not skipped (#968).

The cases need the optional `toml` package (python-frontmatter reads `+++`
blocks only when it is installed); without it the block is never parsed and
the same outcome holds, so the tests run with the package present.
"""
import sqlite3
from pathlib import Path

import pytest

pytest.importorskip("toml")


def _ingest(tmp_path: Path, text: str):
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    (vault / "notes").mkdir(parents=True)
    (vault / "notes" / "2026-06-08-case.md").write_bytes(text.encode("utf-8"))
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    ingest(str(vault), str(db))
    return sqlite3.connect(db)


def test_invalid_toml_block_is_indexed_with_empty_metadata(tmp_path, capsys):
    text = "+++\n## Connections\n- extends: hidden\n+++\n## Connections\n- extends: shown\n"
    conn = _ingest(tmp_path, text)
    try:
        docs = conn.execute("SELECT body, tags FROM docs").fetchall()
        edges = conn.execute(
            "SELECT type, target FROM edges WHERE type != 'references'"
        ).fetchall()
    finally:
        conn.close()
    assert len(docs) == 1
    assert docs[0][0] == "## Connections\n- extends: shown"
    assert docs[0][1] is None
    assert edges == [("extends", "shown")]
    err = capsys.readouterr().err
    assert "invalid TOML frontmatter" in err
    assert "skipping" not in err


def test_valid_toml_block_still_supplies_metadata(tmp_path):
    text = '+++\ntags = ["alpha"]\n+++\nbody\n'
    conn = _ingest(tmp_path, text)
    try:
        (tags,) = conn.execute("SELECT tags FROM docs").fetchone()
    finally:
        conn.close()
    assert tags is not None and "alpha" in tags


def test_invalid_yaml_block_is_still_skipped(tmp_path, capsys):
    conn = _ingest(tmp_path, "---\na: [\n---\nbody\n")
    try:
        (n,) = conn.execute("SELECT count(*) FROM docs").fetchone()
    finally:
        conn.close()
    assert n == 0
    assert "skipping" in capsys.readouterr().err
