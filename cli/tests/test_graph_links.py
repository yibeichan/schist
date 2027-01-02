# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""Graph edges that come from concept links and body wikilinks."""

import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from schist import commands, sqlite_query
from schist.ingest import ingest, wikilink_edge_targets, wikilink_targets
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


PARITY = json.loads(
    (Path(__file__).resolve().parents[2] / "schema" / "wikilink-parity.json")
    .read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", PARITY["targets"], ids=lambda c: c["name"])
def test_wikilink_targets_match_the_shared_cases(case):
    assert wikilink_targets(case["body"]) == case["targets"]


@pytest.mark.parametrize("case", PARITY["resolution"]["cases"], ids=lambda c: c["name"])
def test_wikilink_resolution_matches_the_shared_cases(case):
    tables = PARITY["resolution"]
    assert wikilink_edge_targets(
        case["source"], wikilink_targets(case["body"]),
        set(tables["docs"]), set(tables["concepts"]), case["linked"],
    ) == case["edges"]


@pytest.mark.parametrize("piece", [
    "[", "[[", "[[a|", "]", "`", "` ", "``` ", "\\", "\\`", "- ", "> ", " ", "#", "[[a]]", "x`y``",
])
def test_wikilink_parsing_is_linear_on_a_long_line(piece):
    line = piece * (400_000 // len(piece))
    start = time.monotonic()
    for body in (line, line + "a", "[[" + line, "```\n" + line):
        wikilink_targets(body)
    assert time.monotonic() - start < 5


def test_wikilink_parsing_is_linear_when_openers_find_no_partner():
    # Single backticks inside a ``span``, then many escaped `` runs that each
    # open a span of length one.
    n = 40_000
    body = "``" + " `" * n + " ``" + " \\`` x" * n
    start = time.monotonic()
    wikilink_targets(body)
    assert time.monotonic() - start < 5


def _edges(db: str) -> list[tuple[str, str, str]]:
    conn = sqlite3.connect(db)
    try:
        return sorted(conn.execute("SELECT source, target, type FROM edges"))
    finally:
        conn.close()


def test_ingest_adds_references_edges_for_body_wikilinks(tmp_path, capsys):
    _write(tmp_path, "concepts/foo.md", "---\ntitle: Foo\n---\nSee [[foo]] and [[notes/later.md]].\n")
    _write(tmp_path, "notes/a.md",
           "---\ntitle: A\nconcepts: [foo]\nrelated: '[[notes/later.md]]'\n---\n"
           "See [[concepts/foo.md]] [[notes/later.md]] [[notes/missing.md]] [[stub]]\n"
           "`[[notes/quoted.md]]`\n"
           "## Connections\n- extends: notes/later.md \"why\"\n- related: notes/quoted.md\n")
    _write(tmp_path, "notes/later.md", "---\ntitle: Later\nconcepts: [stub]\n---\n")
    _write(tmp_path, "notes/quoted.md", "---\ntitle: Quoted\n---\n[[FOO]]\n")
    db = str(tmp_path / "schist.db")
    ingest(str(tmp_path), db)
    assert _edges(db) == [
        ("concepts/foo.md", "notes/later.md", "references"),
        ("notes/a.md", "foo", "references"),
        ("notes/a.md", "notes/later.md", "extends"),
        ("notes/a.md", "notes/later.md", "references"),
        ("notes/a.md", "notes/quoted.md", "related"),
        ("notes/a.md", "stub", "references"),
        ("notes/later.md", "stub", "references"),
        ("notes/quoted.md", "foo", "references"),
    ]
    assert "8 edges" in capsys.readouterr().out


def test_a_wikilink_to_another_scope_is_indexed_like_a_connection(tmp_path):
    _write(tmp_path, "notes/wide.md",
           "---\ntitle: Wide\nscope: global\n---\nSee [[notes/narrow.md]].\n"
           "## Connections\n- related: notes/narrow.md\n")
    _write(tmp_path, "notes/narrow.md", "---\ntitle: Narrow\nscope: research/private\n---\n")
    db = str(tmp_path / "schist.db")
    ingest(str(tmp_path), db)
    assert _edges(db) == [
        ("notes/wide.md", "notes/narrow.md", "references"),
        ("notes/wide.md", "notes/narrow.md", "related"),
    ]
