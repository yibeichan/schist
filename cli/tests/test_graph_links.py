# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""Graph edges that come from concept links and body wikilinks."""

from pathlib import Path
from types import SimpleNamespace

from schist import commands, sqlite_query
from schist.ingest import ingest
from schist.viewer import agent


def _write(vault: Path, rel: str, text: str) -> None:
    (vault / rel).parent.mkdir(parents=True, exist_ok=True)
    (vault / rel).write_text(text, encoding="utf-8")


def _path_linked_concepts(tmp_path: Path) -> str:
    """`by-path` is linked only as concepts/by-path.md, `alone` not at all."""
    _write(tmp_path, "concepts/by-path.md", "---\ntitle: By Path\n---\n")
    _write(tmp_path, "concepts/alone.md", "---\ntitle: Alone\n---\n")
    _write(tmp_path, "notes/a.md",
           "---\ntitle: A\n---\n## Connections\n- related: concepts/by-path.md\n")
    db = str(tmp_path / "schist.db")
    ingest(str(tmp_path), db)
    return db


def test_context_counts_a_concept_linked_by_its_file(tmp_path, capsys):
    db = _path_linked_concepts(tmp_path)
    commands.context(SimpleNamespace(depth="standard"), str(tmp_path), db)
    out = capsys.readouterr().out
    assert "by-path: By Path (1 edges)" in out
    assert "alone: Alone (0 edges)" in out


def test_related_finds_a_concept_by_either_name(tmp_path):
    db = sqlite_query.get_db(str(tmp_path), _path_linked_concepts(tmp_path))
    for name in ("by-path", "concepts/by-path.md"):
        assert [(c["direction"], c["id"]) for c in agent.related(db, name)["connections"]] == [
            ("in", "notes/a.md")
        ]
    assert agent.related(db, "alone")["connections"] == []
    db.close()
