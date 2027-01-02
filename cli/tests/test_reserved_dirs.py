# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""`.git` and `.schist` are skipped in any case wherever concepts are looked up."""

import sqlite3

import pytest

from schist.commands import _unknown_concept_slugs


@pytest.mark.parametrize("reserved", [".git", ".GIT", ".Schist", ".schi\ufb06"])
def test_a_concept_file_in_a_reserved_directory_is_unknown(tmp_path, reserved):
    for rel in (f"concepts/{reserved}/hidden.md", "concepts/sub/shown.md"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("# x\n", encoding="utf-8")
    db = str(tmp_path / "schist.db")
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE concepts (slug TEXT PRIMARY KEY)")
    conn.close()

    assert _unknown_concept_slugs(str(tmp_path), db, ["hidden", "shown"]) == ["hidden"]
