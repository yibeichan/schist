# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for the schist-ingest path.

Two layers:

1. **Unit** — call `schist.ingest.ingest()` directly on a tiny vault and
   assert the resulting SQLite DB has the expected rows. Proves the
   in-process call path used by `sqlite_query._run_ingest` and
   `sync._rebuild_index` is correct.

2. **Integration** — build the wheel from `cli/`, install it into a
   fresh venv, and invoke the `schist-ingest` console script end-to-end.
   Proves (a) the wheel includes `schema.sql` as package data, (b) the
   `schist-ingest` entry point is registered, and (c) the installed
   package can ingest a vault without the source tree on disk.

The integration test is the smoke test that catches a packaging
regression — if someone edits `cli/pyproject.toml` in a way that drops
`schema.sql` from the wheel, unit tests pass (source tree still has
the file) but the installed wheel breaks. That's exactly the class of
bug this test is here to catch.
"""

from __future__ import annotations

import os
import json
import shutil
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
from pathlib import Path

import frontmatter
import pytest


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _frontmatter_parity_cases() -> list[dict]:
    fixture = _repo_root() / "schema" / "frontmatter-parser-parity.json"
    return json.loads(fixture.read_text(encoding="utf-8"))


def _write_vault(root: Path) -> None:
    """Materialize a minimal vault with one note, one concept, one edge."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "notes").mkdir(exist_ok=True)
    (root / "concepts").mkdir(exist_ok=True)

    (root / "notes" / "2026-04-16-hello.md").write_text(
        "---\n"
        "title: Hello Ingest\n"
        "date: 2026-04-16\n"
        "tags: [smoke-test]\n"
        "status: draft\n"
        "concepts: [ingestion]\n"
        "---\n"
        "\n"
        "First note body.\n"
        "\n"
        "## Connections\n"
        "- extends: concepts/ingestion.md\n",
        encoding="utf-8",
    )
    (root / "concepts" / "ingestion.md").write_text(
        "---\n"
        "concept: ingestion\n"
        "title: Ingestion\n"
        "---\n"
        "\n"
        "Markdown → SQLite rebuild.\n",
        encoding="utf-8",
    )


def _assert_vault_ingested(db_path: Path) -> None:
    """Common assertions both layers run against the ingested DB."""
    assert db_path.exists(), f"DB not created at {db_path}"
    conn = sqlite3.connect(db_path)
    try:
        titles = {row[0] for row in conn.execute("SELECT title FROM docs")}
        assert "Hello Ingest" in titles, f"docs missing Hello Ingest: {titles}"
        slugs = {row[0] for row in conn.execute("SELECT slug FROM concepts")}
        assert "ingestion" in slugs, f"concepts missing ingestion: {slugs}"
        edge_types = {row[0] for row in conn.execute("SELECT type FROM edges")}
        assert "extends" in edge_types, f"edges missing extends: {edge_types}"
        implicit = conn.execute(
            "SELECT context FROM edges WHERE source = ? AND target = ? AND type = ?",
            ("notes/2026-04-16-hello.md", "ingestion", "references"),
        ).fetchone()
        assert implicit == (None,), "frontmatter concepts should create an implicit references edge"
        file_ref_cols = {row[1] for row in conn.execute("PRAGMA table_info(docs)")}
        assert "file_ref" in file_ref_cols
    finally:
        conn.close()


def test_ingest_honors_configured_content_directory_boundary(tmp_path: Path) -> None:
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "schist.yaml").write_text(
        "directories: [notes]\n",
        encoding="utf-8",
    )
    notes = vault / "notes"
    notes.mkdir()
    (notes / "kept.md").write_text(
        "---\ntitle: Kept\n---\n\nIndexed.\n",
        encoding="utf-8",
    )
    (vault / "README.md").write_text("# Repository documentation\n", encoding="utf-8")
    (vault / "2026-08-25-root-note.md").write_text(
        "---\ntitle: Root note\n---\n\nIndexed root content.\n",
        encoding="utf-8",
    )
    (notes / "README.md").write_text("# Notes guide\n", encoding="utf-8")
    shared = vault / "shared"
    shared.mkdir()
    (shared / "skill.md").write_text(
        "---\ntitle: Excluded\n---\n\nNot indexed.\n",
        encoding="utf-8",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir()

    ingest(str(vault), str(db))

    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT id FROM docs ORDER BY id").fetchall() == [
            ("2026-08-25-root-note.md",),
            ("notes/kept.md",),
        ]


def test_ingest_respects_default_content_roots_when_no_schist_yaml(tmp_path: Path) -> None:
    """No ``schist.yaml`` — the shape of every standard vault — must still be
    bounded, by the packaged ``default.yaml``.

    #574's only boundary test always wrote an explicit ``schist.yaml`` with a
    LIST ``directories``, which returns before the fallback ever runs.  The
    dict-valued default is the branch production actually takes, and it is
    where #578 lived.
    """
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    # Deliberately no schist.yaml.
    notes = vault / "notes"
    notes.mkdir()
    (notes / "kept.md").write_text(
        "---\ntitle: Kept\n---\n\nIndexed.\n",
        encoding="utf-8",
    )
    # `shared` is not among default.yaml's directories, so it stays out even
    # though nothing in this vault says so explicitly.
    shared = vault / "shared"
    shared.mkdir()
    (shared / "skill.md").write_text(
        "---\ntitle: Excluded\n---\n\nNot a vault note.\n",
        encoding="utf-8",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir()

    ingest(str(vault), str(db))

    with sqlite3.connect(db) as conn:
        ids = [r[0] for r in conn.execute("SELECT id FROM docs ORDER BY id")]
    assert ids == ["notes/kept.md"]


def test_default_config_is_read_once_when_it_is_also_the_only_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The no-schist.yaml path used to read default.yaml TWICE (#578).

    Beyond the wasted IO, the two reads were not a unit: the file could change
    between them, and only the first was guarded.  Counting reads is the only
    way to pin this — the return value is identical either way.
    """
    from schist import ingest as ingest_mod

    default_path = ingest_mod._default_schema_path()
    reads: list[str] = []
    real_read_text = Path.read_text

    def counting_read_text(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        if self == default_path:
            reads.append(str(self))
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting_read_text)

    vault = tmp_path / "vault"
    vault.mkdir()
    roots = ingest_mod._configured_content_roots(vault)

    assert "notes" in roots and "shared" not in roots
    assert len(reads) == 1, f"default.yaml read {len(reads)} times: {reads}"


def test_unusable_packaged_directories_fails_loud_instead_of_indexing_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty root set is not a benign default: `ingest` skips every path
    whose first component is not in it, so the index comes out near-empty with
    no error at all — #574's defect in the other direction, and much harder to
    notice than an over-broad index."""
    from schist import ingest as ingest_mod

    for body in ("- notes\n- papers\n", "directories: notes/\n", "directories: {}\n"):
        broken = tmp_path / f"default-{abs(hash(body))}.yaml"
        broken.write_text(body, encoding="utf-8")
        monkeypatch.setattr(ingest_mod, "_default_schema_path", lambda b=broken: b)
        vault = tmp_path / "vault"
        vault.mkdir(exist_ok=True)
        with pytest.raises(RuntimeError, match="no content directories configured"):
            ingest_mod._configured_content_roots(vault)


def test_an_explicitly_empty_directories_list_is_honored_not_treated_as_broken(
    tmp_path: Path,
) -> None:
    """The other direction: `directories: []` in a vault's own schist.yaml is a
    LIST, so it returns before the fallback and must not trip the broken-install
    guard. Otherwise that guard converts a deliberate configuration into a hard
    error."""
    from schist.ingest import _configured_content_roots

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "schist.yaml").write_text("directories: []\n", encoding="utf-8")
    assert _configured_content_roots(vault) == set()


def test_unreadable_default_config_raises_runtime_error_from_the_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fallback read is reached when schist.yaml exists but `directories`
    is not a list — a hand-edited dict, or the key missing entirely.  That
    read was bare, so callers got a raw OSError from one branch of the same
    function that promises RuntimeError from the other (#578)."""
    from schist import ingest as ingest_mod

    default_path = ingest_mod._default_schema_path()
    real_read_text = Path.read_text

    def failing_read_text(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        if self == default_path:
            raise OSError("simulated: default.yaml unreadable")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", failing_read_text)

    vault = tmp_path / "vault"
    vault.mkdir()
    # A DICT `directories` — valid-looking YAML that is not the list shape.
    (vault / "schist.yaml").write_text("directories:\n  notes: notes/\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match="could not read schema config"):
        ingest_mod._configured_content_roots(vault)


@pytest.mark.parametrize("case", _frontmatter_parity_cases(), ids=lambda c: c["name"])
def test_ingest_frontmatter_parser_matches_shared_parity_cases(case: dict) -> None:
    """Python ingest and TS parseNote must agree on frontmatter pre-patching."""
    from schist.ingest import patch_frontmatter_flow_hashtags

    raw = f"---\n{case['frontmatter']}\n---\n\nBody\n"
    post = frontmatter.loads(patch_frontmatter_flow_hashtags(raw))

    for key, value in case["expected"].items():
        assert post.metadata[key] == value


def _slug_parity_cases() -> list[dict]:
    fixture = _repo_root() / "schema" / "concept-slug-parity.json"
    return json.loads(fixture.read_text(encoding="utf-8"))


def test_concept_slug_parity_fixture_is_nontrivial() -> None:
    """An emptied/mangled fixture must fail loudly, not skip-collect green
    (parametrize over an empty list collects as a single skipped test)."""
    assert len(_slug_parity_cases()) >= 20


@pytest.mark.parametrize("case", _slug_parity_cases(), ids=lambda c: c["name"])
def test_concept_slug_matches_shared_parity_cases(case: dict) -> None:
    """Python _normalize_concept_slug and TS normalizeConceptSlug must produce
    byte-identical slugs — the index stores Python's output, delete_note's
    cascade compares against TS's, and any skew silently leaves dangling refs
    (#303). The shared fixture is the single source of truth (#318)."""
    from schist.ingest import _normalize_concept_slug

    assert _normalize_concept_slug(case["input"]) == case["slug"]


def test_concept_slug_normalization_is_linear_on_huge_whitespace() -> None:
    """Edge-strip must be str.strip(chars), not a `^[ws]+|[ws]+$` regex —
    the alternated form backtracks quadratically (~35 min at this size) and
    is reachable from agent-supplied frontmatter on every post-write ingest."""
    import time

    from schist.ingest import _normalize_concept_slug

    big = "a" + " " * 1_000_000 + "b"
    t0 = time.perf_counter()
    assert _normalize_concept_slug(big) == "a-b"
    assert time.perf_counter() - t0 < 5.0  # linear is ~4 ms; huge margin for CI


def _connection_parity_fixture() -> dict:
    fixture = _repo_root() / "schema" / "connection-line-parity.json"
    return json.loads(fixture.read_text(encoding="utf-8"))


def _connection_line_parity_cases() -> list[dict]:
    return _connection_parity_fixture()["lines"]


def _connection_body_parity_cases() -> list[dict]:
    return _connection_parity_fixture()["bodies"]


def test_connection_line_parity_fixture_is_nontrivial() -> None:
    """An emptied/mangled fixture must fail loudly, not skip-collect green."""
    assert len(_connection_line_parity_cases()) >= 15
    assert len(_connection_body_parity_cases()) >= 15


@pytest.mark.parametrize(
    "case", _connection_line_parity_cases(), ids=lambda c: c["name"]
)
def test_connection_re_matches_shared_parity_cases(case: dict) -> None:
    """Python CONNECTION_RE and TS CONNECTION_RE (markdown-parser.ts) must
    agree on every line — Python's parse builds the index while TS's parse
    drives delete_note's cascade and write-time validation, so any skew
    silently diverges the graph from what the tools believe is in it (#338).
    The shared fixture is the single source of truth."""
    from schist.ingest import CONNECTION_RE

    m = CONNECTION_RE.match(case["line"])
    expected = case["expected"]
    if expected is None:
        assert m is None
    else:
        assert m is not None
        conn_type, target, quoted_ctx, dash_ctx = m.groups()
        assert conn_type == expected["type"]
        assert target == expected["target"]
        # Same or-chain parse_connections uses (TS mirrors with ||).
        assert (quoted_ctx or dash_ctx or None) == expected["context"]


@pytest.mark.parametrize(
    "case", _connection_body_parity_cases(), ids=lambda c: c["name"]
)
def test_parse_connections_matches_shared_body_parity_cases(case: dict) -> None:
    """Python parse_connections and TS parseConnections/validateBodyConnectionTypes
    must agree on WHERE a line ends, not just on the per-line regex. Python
    ingest iterates body.splitlines() (breaks on CR/VT/FF/FS/GS/RS/NEL/LS/PS,
    not just \\n); a TS reader that split only on \\n let a bogus connection
    type smuggled across such a separator bypass the #317 vocabulary check
    while ingest still indexed the edge (#359). These whole-body cases pin the
    splitters together across languages."""
    from schist.ingest import (
        normalize_newlines,
        parse_connections,
        scan_connections,
        split_connection_lines,
    )

    edges = parse_connections(case["body"])
    got = [
        {"type": e["type"], "target": e["target"], "context": e["context"]}
        for e in edges
    ]
    assert got == case["edges"]
    scan = scan_connections(split_connection_lines(normalize_newlines(case["body"])))
    assert (None if scan.problem is None else scan.problem[0]) == case["problem"]
    # has_connections_heading (the concept-body refusal) and the near-miss
    # warnings read `heading`, so both languages must agree on it and `end`.
    assert scan.heading == case["heading"]
    assert scan.end == case["end"]


def test_ingest_deduplicates_implicit_concept_edges(tmp_path: Path) -> None:
    """Frontmatter concepts emit one references edge per unique source/target/type."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    _write_note(
        vault,
        "2026-06-08-duplicate-concepts.md",
        "---\n"
        "title: Duplicate Concepts\n"
        "date: 2026-06-08\n"
        "concepts: [ingestion, ingestion]\n"
        "---\n"
        "\n"
        "Body.\n",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute(
            "SELECT source, target, type FROM edges WHERE target = ? AND type = ?",
            ("ingestion", "references"),
        ).fetchall()
    finally:
        conn.close()

    assert rows == [("notes/2026-06-08-duplicate-concepts.md", "ingestion", "references")]


def test_ingest_normalizes_frontmatter_concept_slugs(tmp_path: Path) -> None:
    """Frontmatter concept labels resolve to the same slugs as concept files."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    _write_note(
        vault,
        "2026-06-29-concept-slugs.md",
        "---\n"
        "title: Concept Slugs\n"
        "date: 2026-06-29\n"
        "concepts: [Machine Learning, Writing Drafts]\n"
        "---\n"
        "\n"
        "Body.\n",
    )
    concepts_dir = vault / "concepts"
    concepts_dir.mkdir()
    (concepts_dir / "machine-learning.md").write_text(
        "---\n"
        "concept: machine-learning\n"
        "title: Machine Learning\n"
        "---\n"
        "\n"
        "Canonical concept.\n",
        encoding="utf-8",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        doc_concepts = conn.execute(
            "SELECT concepts FROM docs WHERE id = ?",
            ("notes/2026-06-29-concept-slugs.md",),
        ).fetchone()[0]
        concept_slugs = {
            row[0]
            for row in conn.execute(
                "SELECT slug FROM concepts WHERE slug IN (?, ?, ?, ?)",
                (
                    "machine-learning",
                    "Machine Learning",
                    "writing-drafts",
                    "Writing Drafts",
                ),
            )
        }
        edge_targets = {
            row[0]
            for row in conn.execute(
                "SELECT target FROM edges WHERE source = ? AND type = 'references'",
                ("notes/2026-06-29-concept-slugs.md",),
            )
        }
        machine_learning_edge_count = conn.execute(
            "SELECT COUNT(*) FROM edges WHERE target = ?",
            ("machine-learning",),
        ).fetchone()[0]
    finally:
        conn.close()

    assert json.loads(doc_concepts) == ["machine-learning", "writing-drafts"]
    assert concept_slugs == {"machine-learning", "writing-drafts"}
    assert edge_targets == {"machine-learning", "writing-drafts"}
    assert machine_learning_edge_count == 1


@pytest.mark.parametrize("reference_dir", ["archive", "notes"])
def test_real_concept_metadata_wins_over_reference_stub(
    tmp_path: Path, reference_dir: str
) -> None:
    """A real concept definition is authoritative regardless of file sort order."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    reference_path = vault / reference_dir / "reference.md"
    reference_path.parent.mkdir()
    reference_path.write_text(
        "---\n"
        "title: Reference\n"
        "concepts: [backprop]\n"
        "---\n"
        "\n"
        "References the concept.\n",
        encoding="utf-8",
    )
    concepts_dir = vault / "concepts"
    concepts_dir.mkdir()
    (concepts_dir / "backprop.md").write_text(
        "---\n"
        "concept: backprop\n"
        "title: Backpropagation\n"
        "tags: [machine-learning, optimization]\n"
        "---\n"
        "\n"
        "The algorithm for propagating gradients.\n"
        "\n"
        "Additional detail.\n",
        encoding="utf-8",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        row = conn.execute(
            "SELECT title, description, tags FROM concepts WHERE slug = ?",
            ("backprop",),
        ).fetchone()
    finally:
        conn.close()

    assert row == (
        "Backpropagation",
        "The algorithm for propagating gradients.",
        json.dumps(["machine-learning", "optimization"]),
    )


def test_canonical_concept_not_clobbered_by_later_duplicate(tmp_path: Path) -> None:
    """A later duplicate `concept:` file must not overwrite the first real
    definition. `concepts/` sorts before `notes/`, so without the
    first-definition-wins guard the notes stub would clobber the canonical
    row's description/tags (a regression introduced by the #468 upsert)."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    concepts_dir = vault / "concepts"
    concepts_dir.mkdir()
    (concepts_dir / "backprop.md").write_text(
        "---\n"
        "concept: backprop\n"
        "title: Backpropagation\n"
        "tags: [machine-learning, optimization]\n"
        "---\n"
        "\n"
        "The algorithm for propagating gradients.\n",
        encoding="utf-8",
    )
    notes_dir = vault / "notes"
    notes_dir.mkdir()
    # A stray duplicate `concept:` key in notes/ (sorts AFTER concepts/): bare
    # title, no tags, empty body — exactly the row that would blank the
    # canonical definition under last-wins.
    (notes_dir / "stub.md").write_text(
        "---\n"
        "concept: backprop\n"
        "title: BP\n"
        "---\n",
        encoding="utf-8",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        row = conn.execute(
            "SELECT title, description, tags FROM concepts WHERE slug = ?",
            ("backprop",),
        ).fetchone()
    finally:
        conn.close()

    # The canonical concepts/ definition survives intact.
    assert row == (
        "Backpropagation",
        "The algorithm for propagating gradients.",
        json.dumps(["machine-learning", "optimization"]),
    )


def test_ingest_indexes_file_ref_frontmatter(tmp_path: Path) -> None:
    """`file_ref` is stored as a nullable docs column for query_graph lookup."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    _write_note(
        vault,
        "2026-06-08-file-ref.md",
        "---\n"
        "title: File Ref\n"
        "date: 2026-06-08\n"
        "file_ref: /mnt/data/papers/example.pdf\n"
        "---\n"
        "\n"
        "Body.\n",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        row = conn.execute("SELECT title, file_ref FROM docs WHERE title = 'File Ref'").fetchone()
    finally:
        conn.close()

    assert row == ("File Ref", "/mnt/data/papers/example.pdf")


def test_ingest_preserves_missing_status_as_null(tmp_path: Path) -> None:
    """Missing status frontmatter means undeclared, not draft."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    _write_note(
        vault,
        "2026-06-12-no-status.md",
        "---\ntitle: No Status\ndate: 2026-06-12\n---\n\nBody.\n",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        row = conn.execute("SELECT status FROM docs WHERE title = 'No Status'").fetchone()
    finally:
        conn.close()

    assert row == (None,)


def test_ingest_coerces_non_string_status_to_null(tmp_path: Path) -> None:
    """#278: a non-string status must land as NULL, not a native-affinity value.

    Otherwise `WHERE status = 'draft'` silently misses the row and TS readers
    treating status as a string get a number/bool back.
    """
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    _write_note(
        vault,
        "2026-07-01-int-status.md",
        "---\ntitle: Int Status\ndate: 2026-07-01\nstatus: 42\n---\n\nBody.\n",
    )
    _write_note(
        vault,
        "2026-07-01-list-status.md",
        "---\ntitle: List Status\ndate: 2026-07-01\nstatus: [draft, final]\n---\n\nBody.\n",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        rows = dict(
            conn.execute(
                "SELECT title, status FROM docs WHERE title IN ('Int Status', 'List Status')"
            ).fetchall()
        )
    finally:
        conn.close()

    assert rows["Int Status"] is None
    assert rows["List Status"] is None


def test_ingest_skips_non_string_tag_elements(tmp_path: Path) -> None:
    """Malformed tag list entries are ignored instead of aborting vault ingest."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    _write_note(
        vault,
        "2026-06-26-non-string-tags.md",
        "---\n"
        "title: Non String Tags\n"
        "date: 2026-06-26\n"
        "tags: [2024, '#research', true, null, writing]\n"
        "---\n"
        "\n"
        "Body.\n",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        row = conn.execute("SELECT tags FROM docs WHERE title = 'Non String Tags'").fetchone()
    finally:
        conn.close()

    assert json.loads(row[0]) == ["research", "writing"]


def test_ingest_skips_invalid_utf8_file(tmp_path: Path) -> None:
    """#296: a single non-UTF-8 .md file must be skipped, not abort the vault.

    Previously the read_text() call sat outside the per-file try/except, so a
    UnicodeDecodeError propagated up through ingest(), the DB was closed
    without a commit, and the caller deleted it — a permanent read outage.
    """
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    # A good note that must still be indexed despite the corrupt sibling.
    _write_note(
        vault,
        "2026-07-01-good.md",
        "---\ntitle: Good Note\ndate: 2026-07-01\n---\n\nBody.\n",
    )
    # A .md file containing an invalid UTF-8 byte (0xFF).
    (vault / "notes" / "2026-07-01-corrupt.md").write_bytes(
        b"---\ntitle: Corrupt\n---\n\n\xff\xfe binary junk\n"
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    # Must not raise, and the DB must survive with the good note indexed.
    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute("SELECT title FROM docs ORDER BY title").fetchall()
    finally:
        conn.close()

    titles = [r[0] for r in rows]
    assert "Good Note" in titles
    assert "Corrupt" not in titles


def test_ingest_savepoint_isolates_insert_phase_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#351: an exception AFTER the read/parse phase (type-guarding, INSERTs,
    paper/concept/edge processing) must skip only the offending file.

    Previously only read_text+frontmatter.loads sat inside the per-file
    guard; anything later rolled back the single transaction, `_run_ingest`
    deleted the partial DB, and one bad note became a vault-wide outage.
    """
    import schist.ingest as ingest_mod
    from schist.index_contract import INDEX_SCHEMA_VERSION
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    _write_note(
        vault,
        "2026-07-07-before.md",
        "---\ntitle: Before Poison\ndate: 2026-07-07\nconcepts: [alpha]\n---\n\nBody.\n",
    )
    _write_note(
        vault,
        "2026-07-07-poison.md",
        "---\ntitle: Poison\ndate: 2026-07-07\n---\n\nBody.\n",
    )
    _write_note(
        vault,
        "2026-07-07-zafter.md",
        "---\ntitle: After Poison\ndate: 2026-07-07\nconcepts: [alpha]\n---\n\nBody.\n",
    )

    original = ingest_mod.paper_metadata_from_frontmatter

    def _boom(meta, rel):
        if rel.name == "2026-07-07-poison.md":
            raise RuntimeError("synthetic INSERT-phase failure")
        return original(meta, rel)

    monkeypatch.setattr(ingest_mod, "paper_metadata_from_frontmatter", _boom)

    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    # Must not raise — the caller (_run_ingest) would delete the DB.
    ingest(str(vault), str(db))

    assert db.exists()
    conn = sqlite3.connect(db)
    try:
        titles = {row[0] for row in conn.execute("SELECT title FROM docs")}
        # Completion marker proves the transaction committed despite the
        # mid-loop failure.
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        alpha_edges = {
            row[0]
            for row in conn.execute(
                "SELECT source FROM edges WHERE target = 'alpha' AND type = 'references'"
            )
        }
    finally:
        conn.close()

    assert titles == {"Before Poison", "After Poison"}
    assert version == INDEX_SCHEMA_VERSION
    # Files on both sides of the poison file keep their side-table writes.
    assert alpha_edges == {
        "notes/2026-07-07-before.md",
        "notes/2026-07-07-zafter.md",
    }


def test_ingest_superscript_year_coerces_to_null(tmp_path: Path) -> None:
    """#351 trigger: `"²".isdigit()` is True but int("²") raises, so a
    superscript year aborted the whole rebuild. isdecimal() rejects it
    (year -> NULL) while still accepting every digit int() can parse,
    including non-ASCII decimals like Arabic-Indic."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "papers").mkdir()
    (vault / "papers" / "2026-07-07-superscript.md").write_text(
        '---\ntitle: Superscript Year\nyear: "²"\n---\n\nBody.\n',
        encoding="utf-8",
    )
    (vault / "papers" / "2026-07-07-arabic-indic.md").write_text(
        '---\ntitle: Arabic Indic Year\nyear: "٢٠٢٠"\n---\n\nBody.\n',
        encoding="utf-8",
    )
    _write_note(
        vault,
        "2026-07-07-sibling.md",
        "---\ntitle: Sibling\ndate: 2026-07-07\n---\n\nBody.\n",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        titles = {row[0] for row in conn.execute("SELECT title FROM docs")}
        years = dict(
            conn.execute(
                "SELECT d.title, pm.year FROM docs d "
                "JOIN paper_metadata pm ON pm.doc_id = d.id"
            )
        )
    finally:
        conn.close()

    assert titles == {"Superscript Year", "Arabic Indic Year", "Sibling"}
    assert years["Superscript Year"] is None
    assert years["Arabic Indic Year"] == 2020


def test_ingest_skips_file_symlink_outside_vault(tmp_path: Path) -> None:
    """#342: rglob('*.md') yields *.md FILE symlinks (all Python versions)
    and read_text follows them — external content must not be indexed."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    _write_note(
        vault,
        "2026-07-07-inside.md",
        "---\ntitle: Inside\ndate: 2026-07-07\n---\n\nBody.\n",
    )
    external = tmp_path / "external"
    external.mkdir()
    (external / "secret.md").write_text(
        "---\ntitle: External Secret\n---\n\nOutside the vault.\n",
        encoding="utf-8",
    )
    (vault / "notes" / "escape.md").symlink_to(external / "secret.md")

    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        titles = {row[0] for row in conn.execute("SELECT title FROM docs")}
    finally:
        conn.close()

    assert titles == {"Inside"}


def test_ingest_skips_symlinked_dir_outside_vault(tmp_path: Path) -> None:
    """#342: on early Python 3.12 patch releases (the project floor is
    >=3.12, any patch) rglob('*.md') RECURSES INTO symlinked directories,
    so files under an external dir are yielded without themselves being
    symlinks — only the resolved-path containment check catches them. On
    3.13+ (and current 3.12.x, which backported the glob reimplementation)
    rglob no longer follows directory symlinks and this passes trivially;
    the file-symlink test above exercises the guard on every version."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    _write_note(
        vault,
        "2026-07-07-inside.md",
        "---\ntitle: Inside\ndate: 2026-07-07\n---\n\nBody.\n",
    )
    external = tmp_path / "external"
    external.mkdir()
    (external / "leaked.md").write_text(
        "---\ntitle: Leaked Via Dir\n---\n\nOutside the vault.\n",
        encoding="utf-8",
    )
    (vault / "linked-dir").symlink_to(external, target_is_directory=True)

    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        titles = {row[0] for row in conn.execute("SELECT title FROM docs")}
    finally:
        conn.close()

    assert titles == {"Inside"}


@pytest.mark.parametrize("excluded", [".GIT", ".Schist"])
def test_ingest_skips_symlink_into_excluded_dir_in_any_case(tmp_path: Path, excluded: str) -> None:
    """On a case-insensitive filesystem these name .git and .schist."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    (vault / excluded).mkdir(parents=True)
    (vault / excluded / "config").write_text("---\ntitle: Internal\n---\n", encoding="utf-8")
    _write_note(vault, "2026-07-07-real.md", "---\ntitle: Inside\n---\n\nBody.\n")
    (vault / "notes" / "leak.md").symlink_to(vault / excluded / "config")
    db = tmp_path / "schist.db"

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        titles = {row[0] for row in conn.execute("SELECT title FROM docs")}
    finally:
        conn.close()

    assert titles == {"Inside"}


def test_ingest_keeps_a_real_note_in_a_differently_cased_directory(tmp_path: Path) -> None:
    """The any-case rule is for symlink targets; a note reached without one is
    filtered by its own path, as before."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    (vault / "notes" / ".GIT").mkdir(parents=True)
    (vault / "notes" / ".GIT" / "real.md").write_text("---\ntitle: Kept\n---\n", encoding="utf-8")
    db = tmp_path / "schist.db"

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        titles = {row[0] for row in conn.execute("SELECT title FROM docs")}
    finally:
        conn.close()

    assert titles == {"Kept"}


def test_ingest_nonstring_title_and_topic_fall_back_to_filename(tmp_path: Path) -> None:
    """#352 (d5d4595 follow-up): non-string title/topic candidates must fall
    through to the filename-derived title without dropping the note or
    aborting the rebuild (a list/dict title used to crash the whole ingest
    with a sqlite3 binding error)."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    _write_note(
        vault,
        "2026-07-07-list-title.md",
        "---\ntitle: [ai, ml]\ndate: 2026-07-07\n---\n\nBody.\n",
    )
    _write_note(
        vault,
        "2026-07-07-int-title.md",
        "---\ntitle: 42\ndate: 2026-07-07\n---\n\nBody.\n",
    )
    _write_note(
        vault,
        "2026-07-07-dict-topic.md",
        "---\ntopic: {key: val}\ndate: 2026-07-07\n---\n\nBody.\n",
    )
    # A well-formed sibling that must survive alongside the malformed notes.
    _write_note(
        vault,
        "2026-07-07-sibling.md",
        "---\ntitle: Sibling\ndate: 2026-07-07\n---\n\nBody.\n",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        titles = dict(conn.execute("SELECT id, title FROM docs"))
    finally:
        conn.close()

    assert titles == {
        "notes/2026-07-07-list-title.md": "list title",
        "notes/2026-07-07-int-title.md": "int title",
        "notes/2026-07-07-dict-topic.md": "dict topic",
        "notes/2026-07-07-sibling.md": "Sibling",
    }


def test_ingest_drops_hash_only_tags(tmp_path: Path) -> None:
    """Hash-only tags strip to empty and should not be indexed."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    _write_note(
        vault,
        "2026-06-30-empty-tags.md",
        "---\n"
        "title: Empty Tags\n"
        "date: 2026-06-30\n"
        "tags: ['#', '##', '  #  ', '#research', writing]\n"
        "---\n"
        "\n"
        "Body.\n",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        row = conn.execute("SELECT tags FROM docs WHERE title = 'Empty Tags'").fetchone()
    finally:
        conn.close()

    assert json.loads(row[0]) == ["research", "writing"]


def test_ingest_skips_non_string_concept_elements(tmp_path: Path) -> None:
    """Malformed concept list entries are ignored instead of aborting vault ingest."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    _write_note(
        vault,
        "2026-06-26-non-string-concepts.md",
        "---\n"
        "title: Non String Concepts\n"
        "date: 2026-06-26\n"
        "concepts: [42, machine-learning, true, null, writing]\n"
        "---\n"
        "\n"
        "Body.\n",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        doc_row = conn.execute(
            "SELECT concepts FROM docs WHERE title = 'Non String Concepts'"
        ).fetchone()
        concept_slugs = {
            row[0]
            for row in conn.execute("SELECT slug FROM concepts WHERE slug IN ('machine-learning', 'writing')")
        }
        edge_targets = {
            row[0]
            for row in conn.execute(
                "SELECT target FROM edges WHERE source = ? AND type = 'references'",
                ("notes/2026-06-26-non-string-concepts.md",),
            )
        }
    finally:
        conn.close()

    assert json.loads(doc_row[0]) == ["machine-learning", "writing"]
    assert concept_slugs == {"machine-learning", "writing"}
    assert edge_targets == {"machine-learning", "writing"}


def test_ingest_handles_non_string_concept_key_with_concepts_list(tmp_path: Path) -> None:
    """A non-string `concept:` key must not crash the frontmatter concept loop."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    _write_note(
        vault,
        "2026-06-30-non-string-concept-key.md",
        "---\n"
        "title: Non String Concept Key\n"
        "date: 2026-06-30\n"
        "concept: 2023-10-15\n"
        "concepts: [some-other-slug]\n"
        "---\n"
        "\n"
        "Body.\n",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        doc_row = conn.execute(
            "SELECT concepts FROM docs WHERE title = 'Non String Concept Key'"
        ).fetchone()
        edge_targets = {
            row[0]
            for row in conn.execute(
                "SELECT target FROM edges WHERE source = ? AND type = 'references'",
                ("notes/2026-06-30-non-string-concept-key.md",),
            )
        }
        concept_slugs = {
            row[0]
            for row in conn.execute(
                "SELECT slug FROM concepts WHERE slug = ?",
                ("2026-06-30-non-string-concept-key",),
            )
        }
    finally:
        conn.close()

    assert json.loads(doc_row[0]) == ["some-other-slug"]
    assert concept_slugs == {"2026-06-30-non-string-concept-key"}
    assert edge_targets == set()


def test_ingest_prunes_concept_aliases_for_missing_concepts(tmp_path: Path) -> None:
    """Aliases survive rebuild only while both referenced concepts still exist."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    concepts_dir = vault / "concepts"
    concepts_dir.mkdir()
    for slug in ("dupe", "stale", "canonical"):
        (concepts_dir / f"{slug}.md").write_text(
            f"---\nconcept: {slug}\ntitle: {slug.title()}\n---\n\n{slug}\n",
            encoding="utf-8",
        )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))
    conn = sqlite3.connect(db)
    try:
        conn.executemany(
            """
            INSERT INTO concept_aliases
              (duplicate_slug, canonical_slug, reason, created_by)
            VALUES (?, ?, ?, ?)
            """,
            [
                ("dupe", "canonical", "valid alias", "tester"),
                ("stale", "canonical", "will become dangling", "tester"),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    (concepts_dir / "stale.md").unlink()
    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute(
            """
            SELECT duplicate_slug, canonical_slug, reason
            FROM concept_aliases
            ORDER BY duplicate_slug
            """
        ).fetchall()
    finally:
        conn.close()

    assert rows == [("dupe", "canonical", "valid alias")]


def test_ingest_prunes_self_referential_concept_aliases(tmp_path: Path) -> None:
    """A row aliasing a slug to itself (writable by pre-#489 MCP servers) is
    swept on the next ingest — it would loop any resolver (#490/#495)."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    concepts_dir = vault / "concepts"
    concepts_dir.mkdir()
    for slug in ("dupe", "canonical"):
        (concepts_dir / f"{slug}.md").write_text(
            f"---\nconcept: {slug}\ntitle: {slug.title()}\n---\n\n{slug}\n",
            encoding="utf-8",
        )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))
    conn = sqlite3.connect(db)
    try:
        conn.executemany(
            """
            INSERT INTO concept_aliases
              (duplicate_slug, canonical_slug, reason, created_by)
            VALUES (?, ?, ?, ?)
            """,
            [
                ("dupe", "canonical", "valid alias", "tester"),
                ("canonical", "canonical", "self-loop", "tester"),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute(
            "SELECT duplicate_slug, canonical_slug FROM concept_aliases ORDER BY duplicate_slug"
        ).fetchall()
    finally:
        conn.close()

    assert rows == [("dupe", "canonical")]


@pytest.mark.parametrize("directory", ["concepts", "Concepts"])
def test_ingest_classifies_concept_dir_casefolded(
    tmp_path: Path, directory: str,
) -> None:
    """A file under the concept axis indexes as a concept regardless of the
    directory's casing (#472 family). A byte-exact `rel.parts[0] ==
    'concepts'` test stored `Concepts/<slug>.md` as a plain document while
    `schema --validate` — which case-folds — reported it as a malformed
    concept, so the linter and the indexer disagreed about the same file.
    """
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    concepts_dir = vault / directory
    concepts_dir.mkdir()
    # No `concept:` key — the directory alone must drive classification.
    (concepts_dir / "machine-learning.md").write_text(
        "---\ntitle: Machine Learning\n---\n\nCanonical concept.\n",
        encoding="utf-8",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute(
            "SELECT slug, title FROM concepts",
        ).fetchall()
    finally:
        conn.close()

    assert rows == [("machine-learning", "Machine Learning")]


def test_exact_concept_axis_outranks_earlier_sorting_claimant(
    tmp_path: Path,
) -> None:
    """An off-axis `concept:`-keyed file cannot take a slug from the real
    `concepts/<slug>.md` definition just by being processed first.

    #470's first-definition-wins rule assumed competing claimants sort AFTER
    `concepts/`, which is only true for `notes/`. Any directory sorting before
    it — `Archive/`, `Papers/`, `2026-inbox/`, anything capitalized — claimed
    the slug and left the authoritative definition unindexed.
    """
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "concepts").mkdir()
    (vault / "concepts" / "ml.md").write_text(
        "---\nconcept: ml\ntitle: AUTHORITATIVE\n---\n\nReal definition.\n",
        encoding="utf-8",
    )
    # "Archive" < "concepts" in ASCII, so this file is processed first.
    (vault / "Archive").mkdir()
    (vault / "Archive" / "ml.md").write_text(
        "---\nconcept: ml\ntitle: HIJACKER\n---\n\nStale copy.\n",
        encoding="utf-8",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute("SELECT slug, title FROM concepts").fetchall()
    finally:
        conn.close()

    assert rows == [("ml", "AUTHORITATIVE")]


def test_exact_axis_outranks_casefold_axis(tmp_path: Path) -> None:
    """On a case-sensitive filesystem `concepts/` (exact axis) beats
    `Concepts/` (casefold axis) even though `Concepts/` sorts first.

    The two directories can only coexist where the filesystem tells them
    apart, which is the hub's, so the test skips on a case-insensitive one.
    """
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    # "Concepts" < "concepts" in ASCII, so the casefold copy is processed first.
    (vault / "Concepts").mkdir()
    # exist_ok: on a case-insensitive filesystem this names the directory above.
    (vault / "concepts").mkdir(exist_ok=True)
    if len([p for p in vault.iterdir() if p.name.lower() == "concepts"]) < 2:
        pytest.skip("case-insensitive filesystem: concepts/ and Concepts/ are one directory")
    (vault / "Concepts" / "ml.md").write_text(
        "---\nconcept: ml\ntitle: CASEFOLD AXIS\n---\n\nCasefold copy.\n",
        encoding="utf-8",
    )
    (vault / "concepts" / "ml.md").write_text(
        "---\nconcept: ml\ntitle: AUTHORITATIVE\n---\n\nReal definition.\n",
        encoding="utf-8",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute("SELECT slug, title FROM concepts").fetchall()
    finally:
        conn.close()
    assert rows == [("ml", "AUTHORITATIVE")]


def test_casefold_axis_outranks_off_axis_claimant(tmp_path: Path) -> None:
    """`Concepts/` outranks an off-axis claimant that sorted earlier.

    On a case-insensitive filesystem `Concepts/` IS the reserved axis, so a
    two-tier rank (literal `concepts/` vs everything else) left it tied with
    `Archive/` and arrival order decided — silently preserving the wrong
    metadata. It still yields to a literal `concepts/` definition, which is why
    the tiers cannot be collapsed: on a case-SENSITIVE filesystem the two are
    distinct directories and `Concepts/` sorts first.
    """
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "Archive").mkdir()
    (vault / "Archive" / "ml.md").write_text(
        "---\nconcept: ml\ntitle: HIJACKER\n---\n\nStale copy.\n",
        encoding="utf-8",
    )
    # "Archive" < "Concepts" in ASCII, so the hijacker is processed first.
    (vault / "Concepts").mkdir()
    (vault / "Concepts" / "ml.md").write_text(
        "---\nconcept: ml\ntitle: AUTHORITATIVE\n---\n\nReal definition.\n",
        encoding="utf-8",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute("SELECT slug, title FROM concepts").fetchall()
    finally:
        conn.close()

    assert rows == [("ml", "AUTHORITATIVE")]


def test_casefold_axis_without_concept_key_outranks_off_axis_claimant(
    tmp_path: Path,
) -> None:
    """A modern concept under `Concepts/` — no legacy `concept:` key, so it is
    classified purely by the case-folded directory test — still outranks an
    earlier-sorting off-axis claimant.

    This is the shape `add-concept`/`create_concept` actually write (title and
    tags only), so it is the case that matters in practice; the `concept:`-keyed
    variant is the legacy one.
    """
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "Archive").mkdir()
    (vault / "Archive" / "ml.md").write_text(
        "---\nconcept: ml\ntitle: HIJACKER\n---\n\nStale copy.\n",
        encoding="utf-8",
    )
    (vault / "Concepts").mkdir()
    (vault / "Concepts" / "ml.md").write_text(
        "---\ntitle: AUTHORITATIVE\n---\n\nReal definition.\n",
        encoding="utf-8",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute("SELECT slug, title FROM concepts").fetchall()
    finally:
        conn.close()

    assert rows == [("ml", "AUTHORITATIVE")]


@pytest.mark.parametrize(
    "rel, expected",
    [
        ("concepts/ml.md", 1),
        ("concepts/algorithms/ml.md", 2),  # nested: below a direct child
        ("concepts/a/b/ml.md", 2),
        ("Concepts/ml.md", 3),
        ("CONCEPTS/ml.md", 3),
        ("Archive/ml.md", 4),
        ("notes/ml.md", 4),
        ("conceptsx/ml.md", 4),
        ("ml.md", 4),  # vault root — no directory component at all
    ],
)
def test_concept_axis_rank_tiers(rel: str, expected: int) -> None:
    """The ranking itself, independent of ingest, so the tier boundaries are
    pinned rather than inferred from end-to-end fixtures."""
    from schist.ingest import _concept_axis_rank

    assert _concept_axis_rank(Path(rel)) == expected


def test_nested_concept_file_does_not_shadow_direct_child(tmp_path: Path) -> None:
    """`concepts/algorithms/binary-search.md` sorts BEFORE
    `concepts/binary-search.md`; with both ranked as the reserved axis the
    nested file arrived first and took the slug, silently dropping the
    canonical direct child (#505)."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    (vault / "concepts" / "algorithms").mkdir(parents=True)
    (vault / "concepts" / "algorithms" / "binary-search.md").write_text(
        "---\ntitle: NESTED\n---\n\nNested.\n", encoding="utf-8",
    )
    (vault / "concepts" / "binary-search.md").write_text(
        "---\ntitle: DIRECT\n---\n\nDirect.\n", encoding="utf-8",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute("SELECT slug, title FROM concepts").fetchall()
    finally:
        conn.close()

    assert rows == [("binary-search", "DIRECT")]


def test_matching_stem_outranks_mismatched_concept_key_in_axis(
    tmp_path: Path,
) -> None:
    """Within `concepts/`, a file whose `concept:` key disagrees with its own
    filename cannot block the canonical file that agrees (#479).

    Both files are tier 1, so the axis rank alone cannot separate them and
    arrival order decided: `concepts/aaa.md` carrying `concept: zzz` claimed the
    slug and canonical `concepts/zzz.md`, which sorts later, was dropped from
    the index entirely.
    """
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "concepts").mkdir()
    # "aaa" sorts before "zzz", so the squatter is processed first.
    (vault / "concepts" / "aaa.md").write_text(
        "---\nconcept: zzz\ntitle: MISMATCHED KEY\n---\n\nSquatter.\n",
        encoding="utf-8",
    )
    (vault / "concepts" / "zzz.md").write_text(
        "---\nconcept: zzz\ntitle: CANONICAL\n---\n\nReal definition.\n",
        encoding="utf-8",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute("SELECT slug, title FROM concepts").fetchall()
    finally:
        conn.close()

    assert rows == [("zzz", "CANONICAL")]


@pytest.mark.parametrize("value", ['""', "'   '"])
def test_blank_concept_key_on_axis_falls_back_to_stem(
    tmp_path: Path, value: str,
) -> None:
    """`concept: ""` under the concept axis indexes under the filename stem.

    #482: the blank value normalized to "" and landed a slug-"" row — the
    `isinstance(str)` stem fallback never fires because "" IS a str. The
    directory already declares this a concept, so the stem is the right name;
    refusing would drop a real concept out of the graph over a blank field.
    """
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "concepts").mkdir()
    (vault / "concepts" / "machine-learning.md").write_text(
        f"---\nconcept: {value}\ntitle: Machine Learning\n---\n\nDefinition.\n",
        encoding="utf-8",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute("SELECT slug, title FROM concepts").fetchall()
    finally:
        conn.close()

    assert rows == [("machine-learning", "Machine Learning")]


def test_blank_concept_key_off_axis_is_skipped_with_warning(
    tmp_path: Path, capsys,
) -> None:
    """Off-axis, the empty `concept:` key was the ONLY thing marking the file a
    concept, so there is no name to give it — skip and warn rather than invent
    a slug from an arbitrary filename (#482)."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "notes").mkdir()
    (vault / "notes" / "2026-08-01-scratch.md").write_text(
        '---\nconcept: ""\ntitle: Scratch\n---\n\nNot a concept.\n',
        encoding="utf-8",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        concepts = conn.execute("SELECT slug FROM concepts").fetchall()
        doc_concepts = conn.execute(
            "SELECT concepts FROM docs WHERE id = ?",
            ("notes/2026-08-01-scratch.md",),
        ).fetchone()[0]
    finally:
        conn.close()

    # No empty-slug row, and the doc's own concepts array stays clean.
    assert concepts == []
    assert doc_concepts in (None, "[]")
    assert "`concept:` is empty" in capsys.readouterr().err


def test_blank_concept_key_does_not_suppress_later_files(tmp_path: Path) -> None:
    """Two blank-key files off-axis: the first used to claim slug "" and the
    second was then silently dropped by first-wins. Neither should register,
    and neither should mask the other (#482)."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "notes").mkdir()
    for name in ("aaa", "bbb"):
        (vault / "notes" / f"{name}.md").write_text(
            f'---\nconcept: ""\ntitle: {name.upper()}\n---\n\nBody.\n',
            encoding="utf-8",
        )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        concepts = conn.execute("SELECT slug FROM concepts").fetchall()
        docs = sorted(r[0] for r in conn.execute("SELECT id FROM docs").fetchall())
    finally:
        conn.close()

    assert concepts == []
    # Both files still index as ordinary documents.
    assert docs == ["notes/aaa.md", "notes/bbb.md"]


def test_concept_count_counts_slugs_not_files(tmp_path: Path, capsys) -> None:
    """`Ingested: N concepts` counts distinct slugs. A duplicate that loses the
    rank contest writes no row, so counting every is_concept file overstated the
    table (#479)."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "concepts").mkdir()
    (vault / "concepts" / "aaa.md").write_text(
        "---\nconcept: zzz\ntitle: MISMATCHED KEY\n---\n\nSquatter.\n",
        encoding="utf-8",
    )
    (vault / "concepts" / "zzz.md").write_text(
        "---\nconcept: zzz\ntitle: CANONICAL\n---\n\nReal definition.\n",
        encoding="utf-8",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute("SELECT count(*) FROM concepts").fetchone()[0]
    finally:
        conn.close()

    assert rows == 1
    assert "1 concepts" in capsys.readouterr().out


def test_concept_count_not_inflated_by_references_after_definition(
    tmp_path: Path, capsys,
) -> None:
    """#486: a concept defined once and then referenced by many notes is ONE
    concept. The definition sorts first (`concepts/` < `notes/`), so each later
    reference's INSERT OR IGNORE is a no-op — the printed count must not add one
    per referencing note."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    (vault / "concepts").mkdir(parents=True)
    (vault / "notes").mkdir()
    (vault / "concepts" / "ml.md").write_text(
        "---\nconcept: ml\ntitle: Machine Learning\n---\n\nDefinition.\n",
        encoding="utf-8",
    )
    for i in range(5):
        (vault / "notes" / f"note-{i}.md").write_text(
            f"---\ntitle: Note {i}\nconcepts: [ml]\n---\n\nReferences ml.\n",
            encoding="utf-8",
        )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute("SELECT count(*) FROM concepts").fetchone()[0]
    finally:
        conn.close()

    assert rows == 1
    # The report must equal the table, not 1 + (number of referencing notes).
    assert "1 concepts" in capsys.readouterr().out


def test_concept_count_not_doubled_by_stub_before_definition(
    tmp_path: Path, capsys,
) -> None:
    """#492: when a frontmatter reference is processed BEFORE the concept's own
    definition file (`archive/` sorts before `concepts/`), a stub row is created
    first and the definition then upgrades it. That is still ONE concept — the
    stub-then-definition ordering must not double-count."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    (vault / "archive").mkdir(parents=True)
    (vault / "concepts").mkdir()
    # 'archive' < 'concepts', so this reference is ingested first and plants the
    # stub row before concepts/ml.md is seen.
    (vault / "archive" / "foo.md").write_text(
        "---\ntitle: Foo\nconcepts: [ml]\n---\n\nReferences ml before it is defined.\n",
        encoding="utf-8",
    )
    (vault / "concepts" / "ml.md").write_text(
        "---\nconcept: ml\ntitle: Machine Learning\n---\n\nCanonical definition.\n",
        encoding="utf-8",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute("SELECT count(*) FROM concepts").fetchone()[0]
    finally:
        conn.close()

    assert rows == 1
    assert "1 concepts" in capsys.readouterr().out


def test_ingest_indexes_paper_metadata(tmp_path: Path) -> None:
    """Citation-grade paper frontmatter populates the paper_metadata side table."""
    from schist.ingest import ingest
    from schist.sqlite_query import raw_query

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "papers").mkdir()
    (vault / "papers" / "2026-06-08-example-paper.md").write_text(
        "---\n"
        "title: Example Paper\n"
        "date: 2026-06-08\n"
        "authors:\n"
        "  - Doe, Jane\n"
        "  - Roe, Richard\n"
        "year: 2024\n"
        "venue: Journal of Examples\n"
        "type: journal\n"
        "doi: 10.1234/example\n"
        "arxiv_id: ''\n"
        "pubmed_pmid: '12345678'\n"
        "bibtex_key: doe2024example\n"
        "url: https://doi.org/10.1234/example\n"
        "verification:\n"
        "  verified_on: 2026-06-08\n"
        "  verified_by: codex\n"
        "  verified_against:\n"
        "    - crossref:10.1234/example\n"
        "    - pubmed:12345678\n"
        "---\n"
        "\n"
        "Body.\n",
        encoding="utf-8",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            """
            SELECT pm.*, d.title
            FROM paper_metadata pm
            JOIN docs d ON d.id = pm.doc_id
            WHERE d.title = 'Example Paper'
            """
        ).fetchone()
        query = raw_query(
            conn,
            "SELECT d.title, pm.year FROM docs d JOIN paper_metadata pm ON pm.doc_id = d.id",
        )
    finally:
        conn.close()

    assert row is not None
    assert json.loads(row["authors"]) == ["Doe, Jane", "Roe, Richard"]
    assert row["year"] == 2024
    assert row["venue"] == "Journal of Examples"
    assert row["paper_type"] == "journal"
    assert row["doi"] == "10.1234/example"
    assert row["pubmed_pmid"] == "12345678"
    assert row["bibtex_key"] == "doe2024example"
    assert row["verified"] == 1
    assert row["verified_by"] == "codex"
    assert row["verified_date"] == "2026-06-08"
    assert json.loads(row["verification_sources"]) == [
        "crossref:10.1234/example",
        "pubmed:12345678",
    ]
    assert row["url"] == "https://doi.org/10.1234/example"
    assert query == {"columns": ["title", "year"], "rows": [["Example Paper", 2024]]}


def test_legacy_concept_body_edges_remain_queryable(tmp_path: Path) -> None:
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    _write_vault(vault)
    legacy = vault / "concepts" / "2026-04-16-legacy.md"
    legacy.write_text(
        "---\ntitle: Legacy\ndate: 2026-04-16\n---\n\n"
        "## Connections\n- extends: concepts/ingestion.md\n",
        encoding="utf-8",
    )
    db = tmp_path / "index.db"
    ingest(str(vault), str(db))
    with sqlite3.connect(db) as conn:
        assert conn.execute(
            "SELECT target FROM edges WHERE source = ? AND type = 'extends'",
            (legacy.relative_to(vault).as_posix(),),
        ).fetchall() == [("concepts/ingestion.md",)]


def test_capitalized_papers_is_an_ordinary_document_directory(tmp_path: Path) -> None:
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    other = vault / "Papers"
    other.mkdir(parents=True)
    (other / "ordinary.md").write_text("---\ntitle: Ordinary\n---\n", encoding="utf-8")
    db = tmp_path / "index.db"
    ingest(str(vault), str(db))
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT 1 FROM docs WHERE id = 'Papers/ordinary.md'").fetchone()
        assert conn.execute("SELECT 1 FROM paper_metadata WHERE doc_id = 'Papers/ordinary.md'").fetchone() is None


def test_papers_without_metadata_get_unverified_paper_row(tmp_path: Path) -> None:
    """Every papers/ note gets a row, enabling 'show unverified papers' queries."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "papers").mkdir()
    (vault / "papers" / "2026-06-08-unverified.md").write_text(
        "---\ntitle: Unverified\ndate: 2026-06-08\n---\n\nBody.\n",
        encoding="utf-8",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        row = conn.execute(
            "SELECT verified, doi FROM paper_metadata WHERE doc_id = ?",
            ("papers/2026-06-08-unverified.md",),
        ).fetchone()
    finally:
        conn.close()

    assert row == (0, None)


def test_cli_add_writes_file_ref_frontmatter(tmp_path: Path) -> None:
    """The CLI note-creation path can stamp `file_ref` into frontmatter."""
    from schist.commands import add

    vault = tmp_path / "vault"
    vault.mkdir()
    subprocess.run(["git", "init"], cwd=vault, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=vault, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=vault, check=True)

    args = SimpleNamespace(
        title="CLI File Ref",
        body="body",
        tags=None,
        concepts=None,
        file_ref="/mnt/data/cli.pdf",
        status="draft",
        directory="notes",
    )

    add(args, str(vault), str(vault / ".schist" / "schist.db"))

    written = next((vault / "notes").glob("*-cli-file-ref.md"))
    content = written.read_text(encoding="utf-8")
    assert "file_ref: /mnt/data/cli.pdf" in content


def test_ingest_in_process(tmp_path: Path) -> None:
    """Unit: importable `schist.ingest.ingest()` populates SQLite."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    _write_vault(vault)
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))
    _assert_vault_ingested(db)


def test_sqlite_query_run_ingest_uses_in_process(tmp_path: Path) -> None:
    """Unit: `sqlite_query._run_ingest` routes to schist.ingest.ingest.

    Guards against regressing the subprocess → in-process switch that
    made `pip install schist` viable (the old code shelled out to
    `ingestion/ingest.py` relative to the source tree, which does not
    exist in an installed wheel).
    """
    from schist.sqlite_query import _run_ingest

    vault = tmp_path / "vault"
    _write_vault(vault)
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    _run_ingest(str(vault), str(db))
    _assert_vault_ingested(db)


# ---- Integration: build wheel and invoke the console script --------------


def _run_subprocess(cmd: list, **kwargs) -> subprocess.CompletedProcess:
    """subprocess.run wrapper that surfaces stdout/stderr on CalledProcessError.

    The integration test silences subprocess output by default (so passing
    runs don't spam the test report) — but on failure, the default
    `CalledProcessError("returned non-zero exit status 1")` is uselessly
    opaque in CI. This wrapper re-raises with the captured streams
    appended so the failure log shows what pip / venv / schist-ingest
    actually said.
    """
    kwargs.setdefault("check", True)
    kwargs.setdefault("capture_output", True)
    try:
        return subprocess.run(cmd, **kwargs)
    except subprocess.CalledProcessError as e:
        stdout = (e.stdout or b"").decode("utf-8", errors="replace")
        stderr = (e.stderr or b"").decode("utf-8", errors="replace")
        raise AssertionError(
            f"subprocess failed: {' '.join(map(str, cmd))}\n"
            f"exit code: {e.returncode}\n"
            f"--- stdout ---\n{stdout}\n"
            f"--- stderr ---\n{stderr}"
        ) from e


def _cli_source_dir() -> Path:
    """Path to the cli/ directory regardless of cwd."""
    return Path(__file__).resolve().parent.parent


def _has_uv() -> bool:
    """Check whether uv is available on PATH."""
    return shutil.which("uv") is not None


def _build_wheel(dest: Path) -> Path:
    """Build the schist wheel into dest/. Returns the wheel file path.

    Builds from a copy of cli/ without `build/`, `*.egg-info` and the like:
    setuptools copies sources into `build/lib` but never prunes it, so an
    earlier local build would leak files the current config no longer ships
    into the wheel, and this test would pass on a packaging regression.
    """
    src = dest.parent / "cli-src"
    shutil.copytree(
        _cli_source_dir(), src,
        ignore=shutil.ignore_patterns("build", "*.egg-info", ".venv", "__pycache__", ".pytest_cache"),
    )
    if _has_uv():
        _run_subprocess([
            "uv", "build",
            "--wheel",
            "--out-dir", str(dest),
            str(src),
        ])
    else:
        _run_subprocess([
            sys.executable, "-m", "pip", "wheel",
            "--no-deps",
            "--wheel-dir", str(dest),
            str(src),
        ])
    wheels = list(dest.glob("schist-*.whl"))
    assert len(wheels) == 1, f"expected exactly one wheel, got {wheels}"
    return wheels[0]


def _make_venv(path: Path) -> Path:
    """Create a venv at path and return its python executable."""
    if _has_uv():
        _run_subprocess(["uv", "venv", "--python", sys.executable, str(path)])
        # uv venvs lack pip — install it so the wheel-install step works.
        _run_subprocess(["uv", "pip", "install", "--python", str(path / "bin" / "python"), "pip"])
    else:
        _run_subprocess([sys.executable, "-m", "venv", str(path)])
    return path / "bin" / "python"


@pytest.mark.integration
def test_wheel_install_ships_schema_and_console_script(tmp_path: Path) -> None:
    """Integration: building the wheel and installing it into a fresh
    venv yields a working `schist-ingest` console script that can ingest
    a vault using the bundled schema.sql, and a `schist build` that writes
    the viewer site from the bundled viewer module and index.html.

    Catches packaging regressions that unit tests cannot see — missing
    package-data, un-registered entry points, or paths that only work
    in editable installs.
    """
    wheel_dir = tmp_path / "wheels"
    wheel_dir.mkdir()
    wheel = _build_wheel(wheel_dir)

    venv_dir = tmp_path / "venv"
    venv_py = _make_venv(venv_dir)

    # Install the wheel into the fresh venv. --no-index would be stricter
    # but we need PyPI for the two runtime deps (python-frontmatter, pyyaml).
    _run_subprocess([str(venv_py), "-m", "pip", "install", "--quiet", str(wheel)])

    schist_ingest = venv_dir / "bin" / "schist-ingest"
    assert schist_ingest.exists(), (
        f"schist-ingest console script not installed: listing bin/ = "
        f"{sorted(p.name for p in (venv_dir / 'bin').iterdir())}"
    )

    vault = tmp_path / "vault"
    _write_vault(vault)
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    # Run schist-ingest with the venv's environment so it resolves its
    # deps (frontmatter, yaml) from the venv, not the test-runner env.
    env = os.environ.copy()
    env["PATH"] = f"{venv_dir / 'bin'}{os.pathsep}{env.get('PATH', '')}"
    _run_subprocess(
        [str(schist_ingest), "--vault", str(vault), "--db", str(db)],
        env=env,
    )

    _assert_vault_ingested(db)

    # `schist build` needs the viewer module and its index.html as package
    # data; from a wheel neither is reachable through the repo's viewer/ dir.
    site = tmp_path / "site"
    _run_subprocess(
        [str(venv_dir / "bin" / "schist"), "--vault", str(vault), "build", "--out", str(site)],
        env=env,
    )
    assert sorted(p.name for p in site.iterdir()) == ["graph.json", "index.html", "search-index.json"]
    assert set(json.loads((site / "graph.json").read_text(encoding="utf-8"))) == {"nodes", "links"}


def test_run_ingest_deletes_partial_db_on_failure(tmp_path: Path) -> None:
    """Unit: `_run_ingest` removes the partial DB if ingest raises.

    Without this cleanup, a failure during ingest would leave a docs
    table on disk. The next `get_db()` call would see the table exists,
    set needs_ingest=False, and silently return that stale DB to the
    caller. This test verifies that ANY exception from `ingest()`
    triggers DB removal — exact failure timing within `_ingest_into`
    isn't load-bearing, just that the cleanup is unconditional.
    """
    from schist.sqlite_query import _run_ingest

    vault = tmp_path / "vault"
    _write_vault(vault)
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    # Force ingest to raise after `executescript` has already committed
    # the schema. Wrap `_ingest_into` so the original body runs (schema
    # written, docs/concepts/edges INSERTed) and we raise just before the
    # function returns — the exception propagates out of `ingest()` into
    # `_run_ingest`, which must then delete the partial DB.
    import schist.ingest as ingest_mod

    original = ingest_mod._ingest_into

    class _Boom(Exception):
        pass

    def _explode(*args, **kwargs):
        original(*args, **kwargs)
        raise _Boom("synthetic ingest failure")

    ingest_mod._ingest_into = _explode
    try:
        with pytest.raises(_Boom):
            _run_ingest(str(vault), str(db))
    finally:
        ingest_mod._ingest_into = original

    assert not db.exists(), (
        f"_run_ingest must delete the partial DB on failure but {db} still exists; "
        "next get_db() would trust an empty schema-only DB and serve no rows."
    )


# ---- #69: confidence field round-trip via frontmatter --------------------


def _write_note(vault: Path, name: str, body_block: str) -> None:
    (vault / "notes").mkdir(parents=True, exist_ok=True)
    (vault / "notes" / name).write_text(body_block, encoding="utf-8")


def test_ingest_reads_confidence_from_frontmatter(tmp_path: Path) -> None:
    """#69: `confidence` frontmatter populates `docs.confidence` for valid enum values.

    The schema's CHECK constraint AND ingest.py both gate on
    {'low','medium','high'} — this test exercises the happy path for all
    three and asserts NULL is preserved (no silent default to 'medium').
    """
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    for level in ("low", "medium", "high"):
        _write_note(
            vault,
            f"2026-05-24-{level}.md",
            f"---\ntitle: {level.title()}\ndate: 2026-05-24\nconfidence: {level}\n---\n\nBody.\n",
        )
    # A note that does NOT declare confidence — should land as NULL, not 'medium'.
    _write_note(
        vault,
        "2026-05-24-undeclared.md",
        "---\ntitle: Undeclared\ndate: 2026-05-24\n---\n\nBody.\n",
    )

    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        rows = dict(conn.execute("SELECT title, confidence FROM docs"))
    finally:
        conn.close()

    assert rows == {
        "Low": "low",
        "Medium": "medium",
        "High": "high",
        "Undeclared": None,  # NOT 'medium' — the NULL state is load-bearing.
    }


def test_ingest_skips_invalid_confidence(tmp_path: Path) -> None:
    """#69: garbage confidence value falls back to NULL, not a crash.

    ingest.py validates against the enum before INSERTing. An off-enum
    string (e.g. an LLM hallucinating 'very-high') ingests as NULL —
    safer than CHECK-constraint-rejecting the whole row, which would
    silently drop the doc from the index.
    """
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    _write_note(
        vault,
        "2026-05-24-garbage.md",
        "---\ntitle: Garbage\ndate: 2026-05-24\nconfidence: very-high\n---\n\nBody.\n",
    )

    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        row = conn.execute("SELECT title, confidence FROM docs").fetchone()
    finally:
        conn.close()

    assert row == ("Garbage", None)


def test_ingest_switches_db_to_wal_mode(tmp_path: Path) -> None:
    """#254: schema.sql must put the DB in WAL mode so MCP reads survive the
    post-commit rebuild window. Covers both a fresh ingest and the upgrade
    path (an existing pre-WAL DB re-ingested in place)."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    _write_note(
        vault,
        "2026-07-02-wal.md",
        "---\ntitle: WAL\ndate: 2026-07-02\n---\n\nBody.\n",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    # Simulate a pre-#254 deployment: DB exists in rollback-journal mode.
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE legacy (id INTEGER)")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    conn.commit()
    conn.close()

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("SELECT COUNT(*) FROM docs").fetchone()[0] == 1
    finally:
        conn.close()


def test_ingest_no_wal_env_keeps_rollback_journal(tmp_path: Path, monkeypatch) -> None:
    """#254: SCHIST_NO_WAL=1 opts out of WAL for vaults on network
    filesystems (HPC spokes), where SQLite documents WAL as unsafe."""
    from schist.ingest import ingest

    monkeypatch.setenv("SCHIST_NO_WAL", "1")
    vault = tmp_path / "vault"
    vault.mkdir()
    _write_note(
        vault,
        "2026-07-02-nowal.md",
        "---\ntitle: NoWal\ndate: 2026-07-02\n---\n\nBody.\n",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert conn.execute("SELECT COUNT(*) FROM docs").fetchone()[0] == 1
    finally:
        conn.close()


@pytest.mark.parametrize("value", ["0", "false", "no", "off"])
def test_ingest_no_wal_falsy_values_keep_wal(tmp_path: Path, monkeypatch, value) -> None:
    """#311: SCHIST_NO_WAL=0/false/no/off must NOT disable WAL — plain env
    truthiness treated any non-empty string as an opt-out."""
    from schist.ingest import ingest

    monkeypatch.setenv("SCHIST_NO_WAL", value)
    vault = tmp_path / "vault"
    vault.mkdir()
    _write_note(
        vault,
        "2026-07-07-flag.md",
        "---\ntitle: Flag\ndate: 2026-07-07\n---\n\nBody.\n",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        conn.close()


def test_normalize_concept_slug_matches_ts_whitespace_collapse() -> None:
    """#303: parity with mcp-server normalizeConceptSlug (`/\\s+/g` -> "-").
    A whitespace RUN must collapse to a single dash — `foo--bar` vs `foo-bar`
    skew between the index and delete_note's TS-side cascade comparison
    silently leaves dangling concept refs."""
    from schist.ingest import _normalize_concept_slug

    assert _normalize_concept_slug("foo  bar") == "foo-bar"
    assert _normalize_concept_slug("foo\tbar") == "foo-bar"
    assert _normalize_concept_slug("foo \t\n bar") == "foo-bar"
    assert _normalize_concept_slug("foo\u00a0bar") == "foo-bar"  # NBSP, the realistic copy-paste case
    assert _normalize_concept_slug("  Neural Networks  ") == "neural-networks"
    assert _normalize_concept_slug("already-normal") == "already-normal"


def test_ingest_sets_completion_marker(tmp_path: Path) -> None:
    """#244: a successful ingest must stamp user_version=INDEX_SCHEMA_VERSION
    so get_db can tell a completed (possibly empty) index apart from a
    SIGKILL'd one."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    _write_note(
        vault,
        "2026-07-04-marker.md",
        "---\ntitle: Marker\ndate: 2026-07-04\n---\n\nBody.\n",
    )
    db_path = tmp_path / "schist.db"
    ingest(str(vault), str(db_path))

    conn = sqlite3.connect(db_path)
    try:
        from schist.index_contract import INDEX_SCHEMA_VERSION

        assert (
            conn.execute("PRAGMA user_version").fetchone()[0] == INDEX_SCHEMA_VERSION
        )
    finally:
        conn.close()


def test_ingest_sets_completion_marker_for_empty_vault(tmp_path: Path) -> None:
    """An empty vault is a legitimately empty index — it must still be marked
    complete, or get_db would re-ingest it on every call (#244)."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    db_path = tmp_path / "schist.db"
    ingest(str(vault), str(db_path))

    conn = sqlite3.connect(db_path)
    try:
        from schist.index_contract import INDEX_SCHEMA_VERSION

        assert (
            conn.execute("PRAGMA user_version").fetchone()[0] == INDEX_SCHEMA_VERSION
        )
    finally:
        conn.close()


def test_ingest_reraises_environmental_db_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#353 review blocker: an environmental DB failure (disk full, I/O error)
    mid-rebuild must fail LOUD, not be WARN-skipped like a bad note.

    Otherwise the loop finishes, commits a mostly-empty index, stamps
    user_version, and readers serve the truncation as authoritative long
    after the disk recovers. The per-file guard re-raises
    sqlite3.DatabaseError (except IntegrityError/ProgrammingError, which are
    content-shaped) so the pre-existing fail-and-unlink path runs.
    """
    import schist.ingest as ingest_mod
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    _write_note(
        vault,
        "2026-07-07-ok.md",
        "---\ntitle: Ok\ndate: 2026-07-07\n---\n\nBody.\n",
    )
    _write_note(
        vault,
        "2026-07-07-zsick.md",
        "---\ntitle: Sick\ndate: 2026-07-07\n---\n\nBody.\n",
    )

    original = ingest_mod.paper_metadata_from_frontmatter

    def _disk_full(meta, rel):
        if rel.name == "2026-07-07-zsick.md":
            raise sqlite3.OperationalError("database or disk is full")
        return original(meta, rel)

    monkeypatch.setattr(ingest_mod, "paper_metadata_from_frontmatter", _disk_full)

    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    with pytest.raises(sqlite3.OperationalError):
        ingest(str(vault), str(db))


def test_run_ingest_unlinks_db_on_environmental_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#353 review blocker: the _run_ingest wrapper must delete the partial DB
    on an environmental failure rather than leave a truncated index stamped
    complete for readers to trust.
    """
    import schist.ingest as ingest_mod
    from schist.sqlite_query import _run_ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    _write_note(
        vault,
        "2026-07-07-ok.md",
        "---\ntitle: Ok\ndate: 2026-07-07\n---\n\nBody.\n",
    )
    _write_note(
        vault,
        "2026-07-07-zsick.md",
        "---\ntitle: Sick\ndate: 2026-07-07\n---\n\nBody.\n",
    )

    original = ingest_mod.paper_metadata_from_frontmatter

    def _disk_full(meta, rel):
        if rel.name == "2026-07-07-zsick.md":
            raise sqlite3.OperationalError("disk I/O error")
        return original(meta, rel)

    monkeypatch.setattr(ingest_mod, "paper_metadata_from_frontmatter", _disk_full)

    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    with pytest.raises(sqlite3.OperationalError):
        _run_ingest(str(vault), str(db))

    # No truncated index left behind claiming to be complete.
    assert not db.exists()


def test_ingest_huge_year_coerces_to_null(tmp_path: Path) -> None:
    """#353 review: a decimal year wider than signed 64-bit passes isdecimal()
    and int() but overflows the SQLite bind. It must coerce to NULL (like the
    superscript case), not savepoint-drop the whole note.
    """
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    vault.mkdir()
    _write_note(
        vault,
        "2026-07-07-huge-quoted.md",
        "---\ntitle: Huge Quoted\ndate: 2026-07-07\n"
        'year: "99999999999999999999999"\n---\n\nBody.\n',
    )
    _write_note(
        vault,
        "2026-07-07-huge-unquoted.md",
        "---\ntitle: Huge Unquoted\ndate: 2026-07-07\n"
        "year: 99999999999999999999999\n---\n\nBody.\n",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        rows = dict(
            conn.execute(
                "SELECT d.title, pm.year FROM docs d "
                "JOIN paper_metadata pm ON pm.doc_id = d.id "
                "WHERE d.title IN ('Huge Quoted', 'Huge Unquoted')"
            ).fetchall()
        )
    finally:
        conn.close()

    # Both notes indexed (not dropped); year coerced to NULL.
    assert rows == {"Huge Quoted": None, "Huge Unquoted": None}


def test_ingest_skips_symlink_target_under_skip_dir(tmp_path: Path) -> None:
    """#353 review: a symlink whose resolved target is inside the vault but
    under a SKIP_DIRS directory (.git/.schist) must be skipped. The SKIP_DIRS
    filter checks the link's OWN path, and containment passes because the
    target is inside the vault — so without the resolved-target check, .git
    file contents (e.g. remote URLs with credentials) get indexed.
    """
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    (vault / "notes").mkdir(parents=True)
    (vault / ".git").mkdir()
    (vault / ".git" / "config.md").write_text(
        "# secret\n\n[remote]\n  url = https://user:TOKEN@hub\n", encoding="utf-8"
    )
    _write_note(
        vault,
        "2026-07-07-real.md",
        "---\ntitle: Real Note\ndate: 2026-07-07\n---\n\nBody.\n",
    )
    os.symlink(
        vault / ".git" / "config.md", vault / "notes" / "leak.md"
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        titles = {row[0] for row in conn.execute("SELECT title FROM docs")}
        bodies = [
            row[0] for row in conn.execute("SELECT body FROM docs")
        ]
    finally:
        conn.close()

    assert "Real Note" in titles
    # The .git file content is not indexed via the symlink.
    assert not any("TOKEN@hub" in (b or "") for b in bodies)


# ---------------------------------------------------------------------------
# Bare-script env_flag fallback (#369)
# ---------------------------------------------------------------------------


def test_bare_script_imports_without_env_utils_sibling(tmp_path: Path) -> None:
    """#369: a bare-script hook copy (ingest.py + index_contract.py +
    schema.sql, NO env_utils.py) must import — the #354 revision raised
    ModuleNotFoundError here, breaking ingest on every commit for every
    deployment that refreshed only the documented three files."""
    src = _repo_root() / "cli" / "schist"
    for name in ("ingest.py", "index_contract.py", "schema.sql"):
        shutil.copy(src / name, tmp_path / name)

    probe = (
        "import sys; sys.path.insert(0, sys.argv[1])\n"
        "import ingest\n"
        "print('IMPORT_OK')\n"
    )
    r = subprocess.run(
        [sys.executable, "-c", probe, str(tmp_path)],
        capture_output=True, text=True, timeout=60,
    )
    assert r.returncode == 0, r.stderr
    assert "IMPORT_OK" in r.stdout


def test_bare_script_env_flag_fallback_matches_env_utils(tmp_path: Path) -> None:
    """The inline fallback must be semantically identical to
    env_utils.env_flag — a drifted copy re-creates the #311 strict-bool bug
    (SCHIST_NO_WAL=false flipping journal modes) on exactly the deployments
    that can't see it."""
    from schist.env_utils import env_flag as canonical

    src = _repo_root() / "cli" / "schist"
    for name in ("ingest.py", "index_contract.py", "schema.sql"):
        shutil.copy(src / name, tmp_path / name)

    cases = [None, "", "0", "false", "FALSE", " no ", "off", "1", "true",
             "yes", " x ", "00", "off-ish"]
    probe = (
        "import json, os, sys; sys.path.insert(0, sys.argv[1])\n"
        "import ingest\n"
        "out = []\n"
        "for i, v in enumerate(json.loads(sys.argv[2])):\n"
        "    name = f'SCHIST_TEST_FLAG_{i}'\n"
        "    if v is None: os.environ.pop(name, None)\n"
        "    else: os.environ[name] = v\n"
        "    out.append(ingest.env_flag(name))\n"
        "print(json.dumps(out))\n"
    )
    r = subprocess.run(
        [sys.executable, "-c", probe, str(tmp_path), json.dumps(cases)],
        capture_output=True, text=True, timeout=60,
    )
    assert r.returncode == 0, r.stderr
    got = json.loads(r.stdout.strip().splitlines()[-1])

    expected = []
    for i, v in enumerate(cases):
        name = f"SCHIST_TEST_FLAG_{i}"
        old = os.environ.pop(name, None)
        try:
            if v is not None:
                os.environ[name] = v
            expected.append(canonical(name))
        finally:
            os.environ.pop(name, None)
            if old is not None:
                os.environ[name] = old
    assert got == expected


def test_ingest_entrypoint_reports_a_broken_install_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """The twin of #603's CLI half, one console script over.

    `ingest.main()` had no handler either, so the same broken install produced
    a raw traceback from `schist-ingest`. That path matters more than it looks:
    the MCP server spawns this script (tools.ts) and surfaces its stderr to an
    agent, and it also runs from the post-commit hook — both readers see a
    traceback as an internal crash rather than "reinstall the CLI".

    #603 named only the two `commands.py` call sites; fixing those alone would
    have left this side raising, which is the one-sided-parity shape that put
    #583 and #588 in the tree in the first place.
    """
    from schist import ingest as ingest_mod

    broken = tmp_path / "broken-default.yaml"
    broken.write_text("directories: {}\n", encoding="utf-8")
    monkeypatch.setattr(ingest_mod, "_default_schema_path", lambda: broken)

    vault = tmp_path / "vault"
    vault.mkdir()
    monkeypatch.setattr("sys.argv", [
        "schist-ingest", "--vault", str(vault), "--db", str(tmp_path / "i.sqlite"),
    ])

    with pytest.raises(SystemExit) as exc:
        ingest_mod.main()

    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert err.startswith("Error: "), f"not the CLI's error shape: {err!r}"
    assert "no content directories configured" in err
    assert "reinstall the CLI" in err
    assert "Traceback" not in err


def _connection_file_parity_cases() -> list[dict]:
    return _connection_parity_fixture()["files"]


def test_connection_file_parity_fixture_is_nontrivial() -> None:
    assert len(_connection_file_parity_cases()) >= 6


@pytest.mark.parametrize(
    "case", _connection_file_parity_cases(), ids=lambda c: c["name"]
)
def test_ingest_reads_connections_from_the_unstripped_body(
    tmp_path: Path, case: dict,
) -> None:
    """Ingest reads connections from connection_body (the text after the
    frontmatter's closing line, with CRLF and CR as LF), not
    python-frontmatter's stripped post.content, and stores that same text in
    docs.body for the viewer; frontmatter lines never open a fence or a
    section. The file is written as bytes and read the way ingest reads
    notes. The same cases run through readNoteText in
    connection-line-parity.test.ts."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    (vault / "notes").mkdir(parents=True)
    (vault / "notes" / "2026-06-08-case.md").write_bytes(case["text"].encode("utf-8"))
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    if case.get("ingest_with_toml_parser") == "skipped":
        # An unparsable `+++` block skips the note, as invalid YAML does.
        conn = sqlite3.connect(db)
        try:
            assert conn.execute("SELECT count(*) FROM docs").fetchone() == (0,)
        finally:
            conn.close()
        return

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute(
            "SELECT type, target FROM edges WHERE type != 'references' ORDER BY rowid",
        ).fetchall()
        (body,) = conn.execute("SELECT body FROM docs").fetchone()
    finally:
        conn.close()
    assert rows == [(e["type"], e["target"]) for e in case["edges"]]
    # docs.body, which the viewer renders, is the text the edges came from.
    assert body == case["body"]


def _frontmatter_boundary_fixture() -> dict:
    fixture = _repo_root() / "schema" / "frontmatter-boundary-parity.json"
    return json.loads(fixture.read_text(encoding="utf-8"))


def test_frontmatter_boundary_python_whitespace_is_str_isspace() -> None:
    from schist.ingest import PY_WHITESPACE

    expected = "".join(c for c in map(chr, range(0x110000)) if c.isspace())
    assert PY_WHITESPACE == expected
    assert _frontmatter_boundary_fixture()["python_whitespace"] == expected


@pytest.mark.parametrize(
    "case", _frontmatter_boundary_fixture()["cases"], ids=lambda c: c["name"]
)
def test_note_body_offset_matches_shared_boundary_cases(case: dict) -> None:
    from schist.ingest import connection_body, note_body_offset

    text = case["text"]
    assert text[note_body_offset(text):] == case["body"]
    assert connection_body(text) == case["connection_body"]


@pytest.mark.parametrize(
    "case", _frontmatter_boundary_fixture()["cases"], ids=lambda c: c["name"]
)
def test_note_body_offset_agrees_with_python_frontmatter(case: dict) -> None:
    """note_body_offset writes out python-frontmatter's split; its body,
    stripped and with CRLF and CR turned into LF, is exactly post.content of
    the text as a text-mode read returns it (ingest reads files that way).
    Ingest registers a tomllib handler for `+++` blocks, so TOML cases are
    covered like the others."""
    import frontmatter
    from frontmatter.util import u

    from schist.ingest import normalize_newlines, note_body_offset

    text = case["text"]
    stripped = u(normalize_newlines(text)).strip()
    handler = frontmatter.detect_format(stripped, frontmatter.handlers)
    if handler is None and text.lstrip().startswith("+++"):
        pytest.skip("python-frontmatter has no TOML handler here")
    if handler is None:
        lib_body = stripped
    else:
        try:
            _fm, content = handler.split(stripped)
            lib_body = content.strip()
        except ValueError:
            lib_body = stripped
    assert normalize_newlines(text[note_body_offset(text):]).strip() == lib_body


# Adversarial note bodies of about 1 MB, most of them one line: the
# connection rule must read each in linear time (R3-17 measured minutes on
# the chained-HTML lines before). markdown-parser.ts runs the same set in
# mcp-server/tests/connection-linear.test.ts.
_M = 1_000_000
# Each case builds its note body at size m, so a step can be timed at m and 2m.
_LINEAR_CASES = {
    'chained processing instructions': lambda m: '---\ntitle: t\n---\n' + '## Connections\n' + '<? ?>' * (m // 5) + '\n- extends: a\n',
    'chained CDATA': lambda m: '---\ntitle: t\n---\n' + '## Connections\n' + '<![CDATA[]]>' * (m // 12) + '\n',
    'edge line with a long space run': lambda m: '---\ntitle: t\n---\n' + '## Connections\n- extends: a' + ' ' * m + 'x\n',
    'edge line with a colon chain': lambda m: '---\ntitle: t\n---\n' + '## Connections\n- a:' + 'b:' * (m // 2) + '\n',
    'edge line with an unclosed quote': lambda m: '---\ntitle: t\n---\n' + '## Connections\n- a: b "' + 'x' * m + '\n',
    'edge line with many quote pairs': lambda m: '---\ntitle: t\n---\n' + '## Connections\n- a: b' + ' "' * (m // 2) + '\n',
    'bracket line with escapes': lambda m: '---\ntitle: t\n---\n' + '[' + '\\x' * (m // 2) + '\n## Connections\n- extends: a\n',
    'rule-like line ending in a letter': lambda m: '---\ntitle: t\n---\n' + '## Connections\n' + '-' * m + 'x\n',
    'fence opener with a long info word': lambda m: '---\ntitle: t\n---\n' + '```' + 'a' * m + '!\n## Connections\n- extends: a\n',
    'long run of backticks': lambda m: '---\ntitle: t\n---\n' + '`' * m + 'x!\n## Connections\n',
    'long indentation before a fence': lambda m: '---\ntitle: t\n---\n' + ' ' * m + '```x\n## Connections\n',
    'many edges': lambda m: '---\ntitle: t\n---\n' + '## Connections\n' + '- extends: a\n' * (m // 13),
    'unclosed fence over many lines': lambda m: '---\ntitle: t\n---\n' + '```\n' + 'x\n' * (m // 2),
    # R4-5: the frontmatter hashtag patch on one long flow-collection line.
    'frontmatter flow list of hashtags': lambda m: '---\ntags: [' + '#,' * (m // 2) + ']\n---\nx\n',
}


@pytest.mark.parametrize('name', sorted(_LINEAR_CASES))
def test_connection_rule_is_linear_on_1mb_adversarial_notes(name: str) -> None:
    """Every reader and writer path, and `schema --validate`'s warnings, on a
    1 MB note: each finishes within a few seconds, and growing the note from
    0.25 MB to 1 MB grows its time about fourfold, as linear work does. The slowest step takes
    about 0.4 s at 1 MB on a laptop and about three times that on a CI runner,
    so a fixed one-second ceiling failed on runner speed alone."""
    import gc
    import time

    from schist.commands import _connections_rule_warnings
    from schist.ingest import (
        connection_body,
        parse_connections,
        patch_frontmatter_flow_hashtags,
        scan_note_connections,
    )
    from schist.markdown_io import ConnectionWriteError, insert_connection_line

    def time_steps(text: str) -> dict[str, float]:
        steps = {}
        t = time.perf_counter()
        patch_frontmatter_flow_hashtags(text)
        steps['hashtag patch'] = time.perf_counter() - t
        t = time.perf_counter()
        parse_connections(connection_body(text))
        steps['parse'] = time.perf_counter() - t
        t = time.perf_counter()
        lines, scan = scan_note_connections(text)
        steps['scan'] = time.perf_counter() - t
        t = time.perf_counter()
        try:
            insert_connection_line(text, '- extends: new')
        except ConnectionWriteError:
            pass
        steps['insert'] = time.perf_counter() - t
        t = time.perf_counter()
        _connections_rule_warnings(Path('n.md'), text, lines, scan)
        steps['validate warnings'] = time.perf_counter() - t
        return steps

    def best_of_3(text: str) -> dict[str, float]:
        runs = [time_steps(text) for _ in range(3)]
        return {k: min(r[k] for r in runs) for k in runs[0]}

    build = _LINEAR_CASES[name]
    # Garbage collection pauses and a shared runner's noise land on single
    # runs; with the collector off, the fastest of three runs is stable.
    gc.collect()
    gc.disable()
    try:
        quarter = best_of_3(build(_M // 4))
        full = best_of_3(build(_M))
    finally:
        gc.enable()
    # A backstop for any runner, then the growth: a note four times larger
    # takes about four times as long for linear work and sixteen times for
    # quadratic work, so 8x separates them with room for a loaded runner.
    # Steps too fast to time reliably are left to the backstop.
    slow = {k: round(v, 3) for k, v in full.items() if v >= 5.0}
    assert not slow, slow
    growth = {k: round(full[k] / quarter[k], 1) for k in full if full[k] >= 0.05 and quarter[k] > 0}
    superlinear = {k: g for k, g in growth.items() if g >= 8.0}
    assert not superlinear, superlinear


@pytest.mark.parametrize(
    "case", _connection_parity_fixture()["byte_files"], ids=lambda c: c["name"]
)
def test_ingest_reads_note_bytes_as_shared_cases(tmp_path: Path, case: dict) -> None:
    """A note's bytes, through ingest's own read (read_text, UTF-8): an
    undecodable note is skipped (no docs row, no edges). The MCP server's
    readNoteText refuses the same bytes (connection-line-parity.test.ts)."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    (vault / "notes").mkdir(parents=True)
    (vault / "notes" / "2026-11-02-bytes.md").write_bytes(bytes.fromhex(case["hex"]))
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    ingest(str(vault), str(db))
    conn = sqlite3.connect(db)
    try:
        docs = conn.execute("SELECT count(*) FROM docs").fetchone()[0]
        rows = conn.execute(
            "SELECT type, target FROM edges WHERE type != 'references' ORDER BY rowid",
        ).fetchall()
    finally:
        conn.close()
    assert docs == (1 if case["decodes"] else 0)
    assert rows == [(e["type"], e["target"]) for e in case["edges"]]


def test_near_misses_after_a_problem_report_no_later_heading_as_ignored() -> None:
    """When a problem means no section is read, a later heading is not
    reported as ignored for being later ("only the first section is read"):
    the note's warning already says no connections are indexed."""
    from schist.ingest import (
        connections_heading_near_misses,
        normalize_newlines,
        scan_connections,
        split_connection_lines,
    )

    body = "```\n\u0085\n## Connections\n```\n## Connections\n- a: b\n"
    lines = split_connection_lines(normalize_newlines(body))
    scan = scan_connections(lines)
    assert scan.problem is not None and scan.problem[0] == 1
    later = 'a later ## Connections heading; only the first section is read'
    assert (4, later) not in connections_heading_near_misses(lines, scan.heading, problem=True)
    # Without a problem the later heading is still reported.
    clean = split_connection_lines("## Connections\n- a: b\n## Connections\n")
    assert (2, later) in connections_heading_near_misses(clean, scan_connections(clean).heading)


def test_edge_count_ignores_duplicate_connection_lines(tmp_path: Path, capsys) -> None:
    """A note listing the same connection twice stores one edge row (the
    table's UNIQUE key makes INSERT OR IGNORE a no-op), so the printed edge
    count must say one, not two."""
    from schist.ingest import ingest

    vault = tmp_path / "vault"
    (vault / "notes").mkdir(parents=True)
    (vault / "notes" / "a.md").write_text(
        "---\ntitle: A\n---\n\nBody.\n\n## Connections\n\n"
        "- extends: notes/b\n- extends: notes/b\n",
        encoding="utf-8",
    )
    db = vault / ".schist" / "schist.db"
    db.parent.mkdir(parents=True, exist_ok=True)

    ingest(str(vault), str(db))

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute("SELECT count(*) FROM edges").fetchone()[0]
    finally:
        conn.close()

    assert rows == 1
    assert "1 edges" in capsys.readouterr().out


def test_has_connections_heading_ignores_example_in_fence_with_separator() -> None:
    """A closed fence holding U+0085 and a `## Connections` example line is
    not a heading (a concept body may carry it); a real heading after the
    fence, an unclosed fence and a fence line an unmarked separator could
    expose still count (#901)."""
    from schist.ingest import has_connections_heading

    nel = "\u0085"
    assert not has_connections_heading(
        f"Concept definition.\n\n```text\nexample{nel}text\n## Connections\n```\n"
    )
    assert has_connections_heading(
        f"```\n{nel}\n## Connections\n```\n## Connections\n- a: b\n"
    )
    assert has_connections_heading(f"```\n{nel}\n## Connections\n- a: b\n")
    assert has_connections_heading(f"```\nx{nel}```\n## Connections\n- a: b\n```\n")


def test_schema_is_read_as_utf8_under_an_ascii_locale(tmp_path):
    """#962: schema.sql has non-ASCII text, so the locale codec is not enough."""
    import subprocess
    import sys

    cli_dir = Path(__file__).resolve().parents[1]
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "note.md").write_text("---\ntitle: note\n---\n\nBody.\n", encoding="utf-8")
    db = tmp_path / "index.db"

    env = {
        **os.environ,
        "LC_ALL": "C",
        "LANG": "C",
        "PYTHONCOERCECLOCALE": "0",
        "PYTHONUTF8": "0",
    }
    script = (
        "import sys; sys.path.insert(0, %r)\n"
        "from schist.ingest import ingest\n"
        "ingest(%r, %r)\n"
    ) % (str(cli_dir), str(vault), str(db))

    result = subprocess.run(
        [sys.executable, "-c", script], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert db.exists()


@pytest.mark.parametrize("case", json.loads(
    (Path(__file__).resolve().parents[2] / "schema" / "reserved-dir-parity.json")
    .read_text(encoding="utf-8")), ids=lambda c: ascii(c["path"]))
def test_in_skipped_dir_matches_the_shared_parity_cases(case: dict) -> None:
    from schist.ingest import in_skipped_dir

    assert in_skipped_dir(Path(case["path"])) is case["reserved"]
