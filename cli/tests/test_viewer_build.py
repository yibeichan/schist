# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for schist.viewer.build — the static graph + search index builder.

These tests exercise the pure functions (`normalize_endpoint`, `build_graph`,
`build_search_index`) against an in-memory SQLite database shaped like the
real vault DB so that a schema drift in `cli/schist/schema.sql` or the builder
would be caught by CI instead of slipping through to a broken static build.

`TestShapeContract` checks the builder's output against what `index.html`
reads, and `TestSchistBuildCommand` runs `schist build` itself (#432: the CLI
used to carry its own builder, whose output the page could not render).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from schist.viewer import build

REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# Fixture: an in-memory DB mirroring the schist.db schema + a handful of rows
# ---------------------------------------------------------------------------


@pytest.fixture
def vault_db() -> sqlite3.Connection:
    """Build an in-memory DB with the subset of tables `build.py` reads.

    Mirrors the production schema.sql for docs/concepts/edges. Kept minimal
    (no triggers, no FTS) because build.py doesn't touch those.
    """
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE docs (
            id          TEXT PRIMARY KEY,
            title       TEXT NOT NULL,
            date        TEXT,
            status      TEXT DEFAULT 'draft',
            tags        TEXT,
            concepts    TEXT,
            body        TEXT NOT NULL,
            scope       TEXT DEFAULT 'global',
            source      TEXT,
            created_at  TEXT DEFAULT (datetime('now')),
            updated_at  TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE concepts (
            slug        TEXT PRIMARY KEY,
            title       TEXT NOT NULL,
            description TEXT,
            tags        TEXT,
            created_at  TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE edges (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            source      TEXT NOT NULL,
            target      TEXT NOT NULL,
            type        TEXT NOT NULL,
            context     TEXT,
            created_at  TEXT DEFAULT (datetime('now')),
            UNIQUE(source, target, type)
        );
        """
    )
    # Two normal notes
    conn.execute(
        "INSERT INTO docs (id, title, date, status, tags, concepts, body) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "notes/2026-01-01-attention.md",
            "Attention is all you need",
            "2026-01-01",
            "final",
            '["transformer", "attention"]',
            '["attention"]',
            "Self-attention body text with enough content to excerpt.",
        ),
    )
    conn.execute(
        "INSERT INTO docs (id, title, date, status, tags, concepts, body) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "notes/2026-02-14-dropout.md",
            "Dropout",
            "2026-02-14",
            "draft",
            None,
            '["regularization"]',
            "Dropout notes body.",
        ),
    )
    # A concept markdown file (must be excluded from the note nodes)
    conn.execute(
        "INSERT INTO docs (id, title, date, status, tags, concepts, body) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "concepts/attention.md",
            "Attention",
            None,
            "final",
            None,
            None,
            "Concept body — should NOT appear as a note in the graph.",
        ),
    )
    # Concept nodes
    conn.execute(
        "INSERT INTO concepts (slug, title, description, tags) VALUES (?, ?, ?, ?)",
        ("attention", "Attention", "Mechanism for weighting inputs", '["ml"]'),
    )
    conn.execute(
        "INSERT INTO concepts (slug, title, description, tags) VALUES (?, ?, ?, ?)",
        ("regularization", "Regularization", "Preventing overfitting", None),
    )
    # Edges
    conn.execute(
        "INSERT INTO edges (source, target, type, context) VALUES (?, ?, ?, ?)",
        ("notes/2026-01-01-attention.md", "attention", "applies-method-of", "core"),
    )
    # An edge whose target is a concept stored as concepts/<slug>.md path —
    # build.py must normalise this to the bare slug.
    conn.execute(
        "INSERT INTO edges (source, target, type, context) VALUES (?, ?, ?, ?)",
        ("notes/2026-02-14-dropout.md", "concepts/regularization.md", "extends", None),
    )
    # A dangling edge — target isn't in the graph, should be silently skipped
    conn.execute(
        "INSERT INTO edges (source, target, type, context) VALUES (?, ?, ?, ?)",
        ("notes/2026-01-01-attention.md", "[external-ref]", "related", None),
    )
    conn.commit()
    return conn


# ---------------------------------------------------------------------------
# normalize_endpoint — pure function, no DB
# ---------------------------------------------------------------------------


class TestNormalizeEndpoint:
    def test_strips_concepts_prefix_and_md_suffix(self):
        assert build.normalize_endpoint("concepts/attention.md") == "attention"

    def test_strips_concepts_prefix_without_md(self):
        assert build.normalize_endpoint("concepts/attention") == "attention"

    def test_note_path_preserved_with_md(self):
        """Regression for the pre-PR#27 bug: note paths must keep their
        .md suffix so they can match the `id` in docs table."""
        assert (
            build.normalize_endpoint("notes/2026-01-01-foo.md")
            == "notes/2026-01-01-foo.md"
        )

    def test_papers_path_preserved(self):
        """Papers/ is a note-style directory — don't strip anything."""
        assert build.normalize_endpoint("papers/neurips.md") == "papers/neurips.md"

    def test_bare_slug_unchanged(self):
        assert build.normalize_endpoint("attention") == "attention"

    def test_external_reference_unchanged(self):
        """External refs like `[some-paper]` shouldn't be mangled either."""
        assert build.normalize_endpoint("[external-ref]") == "[external-ref]"


# ---------------------------------------------------------------------------
# build_graph — nodes, links, deduplication, dangling edge skip
# ---------------------------------------------------------------------------


class TestBuildGraph:
    def test_notes_and_concepts_become_nodes(self, vault_db):
        graph = build.build_graph(vault_db)
        ids = {n["id"] for n in graph["nodes"]}
        # Two notes + two concept nodes
        assert "notes/2026-01-01-attention.md" in ids
        assert "notes/2026-02-14-dropout.md" in ids
        assert "attention" in ids
        assert "regularization" in ids

    def test_concept_markdown_excluded_from_note_nodes(self, vault_db):
        """`concepts/attention.md` row in docs MUST NOT produce a second
        node — the canonical node comes from the concepts table."""
        graph = build.build_graph(vault_db)
        ids = [n["id"] for n in graph["nodes"]]
        # Only one "attention" node, not two
        assert ids.count("attention") == 1
        assert "concepts/attention.md" not in ids

    def test_note_node_shape(self, vault_db):
        graph = build.build_graph(vault_db)
        note = next(
            n for n in graph["nodes"] if n["id"] == "notes/2026-01-01-attention.md"
        )
        assert note["label"] == "Attention is all you need"
        assert note["type"] == "note"
        assert note["date"] == "2026-01-01"
        assert note["status"] == "final"
        assert note["tags"] == ["transformer", "attention"]

    def test_concept_node_shape(self, vault_db):
        graph = build.build_graph(vault_db)
        concept = next(n for n in graph["nodes"] if n["id"] == "attention")
        assert concept["type"] == "concept"
        assert concept["label"] == "Attention"
        assert concept["description"] == "Mechanism for weighting inputs"

    def test_edge_endpoints_normalised(self, vault_db):
        """An edge whose target is stored as `concepts/regularization.md`
        must be normalised to the bare slug `regularization` so the link
        connects to the concept node."""
        graph = build.build_graph(vault_db)
        matching = [
            l for l in graph["links"]
            if l["source"] == "notes/2026-02-14-dropout.md"
            and l["target"] == "regularization"
        ]
        assert len(matching) == 1
        assert matching[0]["type"] == "extends"

    def test_dangling_edge_skipped(self, vault_db):
        """Edges whose endpoint isn't in the node set (e.g. `[external-ref]`)
        must be silently skipped, not emitted with a broken target."""
        graph = build.build_graph(vault_db)
        # No link should reference "[external-ref]"
        for link in graph["links"]:
            assert link["target"] != "[external-ref]"
            assert link["source"] != "[external-ref]"

    def test_link_context_preserved(self, vault_db):
        graph = build.build_graph(vault_db)
        core_link = next(
            l for l in graph["links"]
            if l["target"] == "attention" and l["type"] == "applies-method-of"
        )
        assert core_link["context"] == "core"

    def test_output_json_serializable(self, vault_db):
        """Whatever build_graph returns must round-trip through JSON."""
        graph = build.build_graph(vault_db)
        serialized = json.dumps(graph)
        restored = json.loads(serialized)
        assert restored == graph


# ---------------------------------------------------------------------------
# build_search_index — document store + excerpts
# ---------------------------------------------------------------------------


class TestBuildSearchIndex:
    def test_documents_and_store_for_notes_only(self, vault_db):
        index = build.build_search_index(vault_db)
        doc_ids = {d["id"] for d in index["documents"]}
        assert "notes/2026-01-01-attention.md" in doc_ids
        assert "notes/2026-02-14-dropout.md" in doc_ids
        # concepts/ files MUST be excluded from the search index
        assert "concepts/attention.md" not in doc_ids
        assert set(index["store"].keys()) == doc_ids

    def test_document_shape(self, vault_db):
        index = build.build_search_index(vault_db)
        doc = next(
            d for d in index["documents"] if d["id"] == "notes/2026-01-01-attention.md"
        )
        # lunr expects the tags field to be a space-joined string, not an array
        assert doc["tags"] == "transformer attention"
        assert doc["title"] == "Attention is all you need"
        assert doc["date"] == "2026-01-01"

    def test_store_keeps_full_body_tags_array(self, vault_db):
        """The store section keeps the full body and tags-as-array for the
        detail panel, even though `documents` section has truncated body."""
        index = build.build_search_index(vault_db)
        store = index["store"]["notes/2026-01-01-attention.md"]
        assert store["tags"] == ["transformer", "attention"]
        assert store["body"].startswith("Self-attention body text")

    def test_store_lists_every_indexed_edge_of_the_note(self, vault_db):
        """The detail panel lists a note's outgoing connections from the
        index, including those whose target is not a node, so an indexed
        edge is never hidden by how the body renders or by a missing node."""
        vault_db.execute(
            "INSERT INTO edges (source, target, type, context) VALUES (?, ?, ?, ?)",
            ("notes/2026-01-01-attention.md", "notes/not-a-node.md", "extends", "why"),
        )
        vault_db.commit()
        graph = build.build_graph(vault_db)
        index = build.build_search_index(vault_db)
        edges = index["store"]["notes/2026-01-01-attention.md"]["edges"]
        rows = vault_db.execute(
            "SELECT type, target FROM edges WHERE source = ? ORDER BY id",
            ("notes/2026-01-01-attention.md",),
        ).fetchall()
        assert [(e["type"], e["target"]) for e in edges] == rows
        assert {"type": "extends", "target": "notes/not-a-node.md",
                "peer": "notes/not-a-node.md", "context": "why"} in edges
        # The graph drops the unresolvable edge; the store keeps it.
        assert not any(link["target"] == "notes/not-a-node.md" for link in graph["links"])

    def test_store_body_is_the_indexed_text_unchanged(self, vault_db):
        """docs.body is the text ingest read the connections from; the panel
        renders it as stored, not stripped (an indented first line stays an
        indented code block)."""
        vault_db.execute(
            "INSERT INTO docs (id, title, body) VALUES (?, ?, ?)",
            ("notes/2026-03-02-indented.md", "Indented", "    ## Connections\n    - extends: x"),
        )
        vault_db.commit()
        index = build.build_search_index(vault_db)
        assert index["store"]["notes/2026-03-02-indented.md"]["body"] == "    ## Connections\n    - extends: x"

    def test_panel_lists_outgoing_connections_from_the_store(self):
        page = build.INDEX_HTML.read_text(encoding="utf-8")
        assert "...(meta.edges || []).map(e =>" in page
        assert "const outgoing = links.filter" not in page

    def test_body_excerpt_truncated_and_flattened(self, vault_db):
        """The documents section's body is truncated to 500 chars and has
        newlines flattened to spaces (so lunr indexes cleanly)."""
        # Insert a doc with a long, multi-line body
        vault_db.execute(
            "INSERT INTO docs (id, title, date, status, tags, concepts, body) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "notes/2026-03-01-long.md",
                "Long Note",
                "2026-03-01",
                "draft",
                None,
                None,
                "line1\nline2\n" + ("x" * 600),
            ),
        )
        vault_db.commit()
        index = build.build_search_index(vault_db)
        doc = next(d for d in index["documents"] if d["id"] == "notes/2026-03-01-long.md")
        assert len(doc["body"]) <= 500
        assert "\n" not in doc["body"]

    def test_output_json_serializable(self, vault_db):
        index = build.build_search_index(vault_db)
        serialized = json.dumps(index)
        restored = json.loads(serialized)
        assert restored == index


# ---------------------------------------------------------------------------
# End-to-end: run build.main() against a real DB file
# ---------------------------------------------------------------------------


class TestBuildE2E:
    def test_main_writes_graph_and_search_index_files(self, tmp_path, vault_db):
        """`python -m schist.viewer.build --db X --out Y` writes both JSON
        files with the expected top-level keys, plus the page."""
        # Persist the in-memory vault_db to disk
        db_path = tmp_path / "schist.db"
        disk_db = sqlite3.connect(str(db_path))
        try:
            vault_db.backup(disk_db)
        finally:
            disk_db.close()

        out_dir = tmp_path / "out"

        build.main(["--db", str(db_path), "--out", str(out_dir)])

        graph_out = out_dir / "graph.json"
        search_out = out_dir / "search-index.json"
        assert graph_out.is_file()
        assert search_out.is_file()
        assert (out_dir / "index.html").read_text(encoding="utf-8") == build.render_page(
            build.INDEX_HTML.read_text(encoding="utf-8"))

        graph = json.loads(graph_out.read_text())
        assert "nodes" in graph and "links" in graph
        assert len(graph["nodes"]) >= 4  # 2 notes + 2 concepts

        search = json.loads(search_out.read_text())
        assert "documents" in search and "store" in search
        assert len(search["documents"]) >= 2  # 2 notes

    def test_main_errors_on_missing_db(self, tmp_path):
        """Missing --db path → clean SystemExit with a helpful message."""
        missing = tmp_path / "absent.db"
        out_dir = tmp_path / "out"
        with pytest.raises(SystemExit) as exc_info:
            build.main(["--db", str(missing), "--out", str(out_dir)])
        assert "database not found" in str(exc_info.value)


# ---------------------------------------------------------------------------
# Shape contract: what the builder writes is what index.html reads
# ---------------------------------------------------------------------------


def _persist(conn: sqlite3.Connection, path: Path) -> Path:
    disk = sqlite3.connect(str(path))
    try:
        conn.backup(disk)
    finally:
        disk.close()
    return path


# Property reads in index.html, by the variable names the page uses for each
# kind of object. A trailing `(` marks a method call (`meta.appendChild(`), and
# D3 adds its own simulation fields to nodes and resolves link endpoints in
# place, so neither comes from the builder.
_D3_FIELDS = {"x", "y", "fx", "fy", "vx", "vy", "index", "source", "target"}


def _page_reads(page: str, receivers: tuple[str, ...]) -> set[str]:
    alt = "|".join(receivers)
    return set(re.findall(rf"\b(?:{alt})\??\.([A-Za-z_]\w*)\b(?!\s*\()", page))


class TestShapeContract:
    """Pins both sides of the build → page interface: the files and top-level
    keys the page loads, the node types it branches on, and every field it
    reads from a node, a store entry or a link. If the page starts reading a
    field the builder does not write, or the builder stops writing one the
    page reads, a test here fails instead of the viewer rendering blanks."""

    PAGE = build.INDEX_HTML.read_text(encoding="utf-8")

    def test_external_scripts_are_pinned_with_integrity(self):
        """The page holds every note's full text, so a CDN script it loads must
        be an exact version checked by Subresource Integrity, not a floating
        `d3@7` the CDN can change under it."""
        tags = re.findall(r"<script\b[^>]*\bsrc=\"(https?://[^\"]+)\"[^>]*>", self.PAGE)
        assert len(tags) >= 2  # d3 and lunr; guards against a regex that matches nothing
        for tag in re.findall(r"<script\b[^>]*\bsrc=\"https?://[^>]*>", self.PAGE):
            src = re.search(r'src="([^"]+)"', tag).group(1)
            assert re.search(r"@\d+\.\d+\.\d+/", src), f"unpinned version: {src}"
            assert re.search(r'integrity="sha(256|384|512)-[A-Za-z0-9+/=]+"', tag), f"no integrity: {src}"
            assert 'crossorigin="anonymous"' in tag, f"no crossorigin: {src}"

    def test_button_rows_reset_the_browser_button_look(self):
        """Result and connection rows are <button>s. Without a reset they take
        the browser's default button background and text colour, so on the
        dark page each row is a white box with dark text."""
        # The graph script's buttons are rows; the Ask panel's are styled
        # buttons, checked in test_ask_buttons_are_styled.
        main = self.PAGE[:self.PAGE.index("// ── Ask the vault")]
        classes = set(re.findall(r'el\("button",\s*"([\w-]+)', main))
        rows = {"result-item", "conn-item"}
        assert rows <= classes  # guards against a regex that matches nothing
        css = re.sub(r"/\*.*?\*/", "", self.PAGE, flags=re.S)
        rules = re.findall(r"([^{}]+)\{([^}]*)\}", css)
        for cls in classes:
            decls = " ".join(body for sel, body in rules
                             if f".{cls}" in [s.strip() for s in sel.split(",")])
            assert re.search(r"background:\s*(transparent|none)", decls), f".{cls} keeps the button background"
            if cls in rows:
                assert re.search(r"color:\s*inherit", decls), f".{cls} keeps the button text colour"
                assert re.search(r"text-align:\s*left", decls), f".{cls} keeps centred button text"
            else:
                # Chips are styled buttons, not rows: they set their own colour.
                assert re.search(r"(?<![-\w])color:\s*\S", decls), f".{cls} keeps the button text colour"

    def test_rebuild_bar_is_hidden_unless_the_server_answers(self):
        """The Rebuild button needs a server with /api/status; served as plain
        static files the page must look as before. The rebuild POST carries
        the X-Schist-Rebuild header the server requires, which a cross-site
        form cannot send."""
        assert re.search(r'<div id="build-bar" hidden>', self.PAGE)
        assert 'fetch("api/status"' in self.PAGE
        post = re.search(r'fetch\("api/rebuild",\s*\{([^}]*\{[^}]*\}[^}]*)\}', self.PAGE)
        assert post, "no POST to api/rebuild found"
        assert 'method: "POST"' in post.group(1)
        assert '"X-Schist-Rebuild": "1"' in post.group(1)

    def test_a_site_from_older_viewer_code_shows_stale(self):
        """`viewer_current: false` marks the site stale; a server that
        predates the field (undefined) must not."""
        assert re.search(r'const oldViewer = st\.viewer_current === false;', self.PAGE)
        assert re.search(r'const stale = behind \|\| oldViewer;', self.PAGE)

    def test_ask_panel_is_hidden_unless_the_server_has_an_agent(self):
        """The Ask button needs `schist serve`; served as plain static files the
        page must look as before. Every agent POST (chat, approve, reject)
        carries the X-Schist-Agent header the server requires."""
        assert re.search(r'<button id="ask-btn" type="button" hidden>', self.PAGE)
        assert 'fetch("api/agent/status"' in self.PAGE
        assert re.search(r'const HDR = \{[^}]*"X-Schist-Agent": "1"', self.PAGE)
        chat = re.search(r'fetch\("api/agent/chat",\s*\{([^}]*)\}', self.PAGE)
        assert chat and 'method: "POST"' in chat.group(1) and "headers: HDR" in chat.group(1)
        decide = re.search(r'fetch\(`api/proposals/\$\{encodeURIComponent\(p\.id\)\}/\$\{action\}`,\s*\{([^}]*)\}', self.PAGE)
        assert decide and 'method: "POST"' in decide.group(1) and "headers: HDR" in decide.group(1)

    def test_ask_answers_render_through_the_sanitized_renderer(self):
        """Agent answers quote vault text, so they render through renderBody
        (DOMPurify) and citations are added as DOM nodes, never as HTML."""
        assert "renderMarkdown: renderBody" in self.PAGE
        ask = self.PAGE[self.PAGE.index("// ── Ask the vault"):]
        assert "viewer.renderMarkdown(target, md)" in ask
        assert "innerHTML" not in ask and "insertAdjacentHTML" not in ask

    def test_ask_buttons_are_styled(self):
        """Every button the Ask panel builds sets its own background and colour,
        so none renders as a default white button on the dark page."""
        ask = self.PAGE[self.PAGE.index("// ── Ask the vault"):]
        classes = {c.split()[0] for c in re.findall(r'el\("button",\s*"([\w -]+)', ask)}
        assert {"cite", "src", "proposal-chip", "p-approve", "p-reject"} <= classes
        css = re.sub(r"/\*.*?\*/", "", self.PAGE, flags=re.S)
        rules = re.findall(r"([^{}]+)\{([^}]*)\}", css)
        for cls in classes:
            decls = " ".join(body for sel, body in rules
                             if any(re.search(rf"\.{cls}(?![\w-])", part) for part in sel.split(",")))
            assert re.search(r"background:", decls), f".{cls} keeps the button background"
            assert re.search(r"(?<![-\w])color:", decls), f".{cls} keeps the button text colour"

    @staticmethod
    def _policy(page):
        csp = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', page)
        assert csp, "the page declares no Content-Security-Policy"
        return {d.split()[0]: d.split()[1:] for d in csp.group(1).split(";") if d.strip()}

    def test_scripts_are_limited_to_pinned_files_and_the_page_own(self):
        """#761: with no script-src the browser ran any script that got past
        DOMPurify. The policy names exactly the CDN files the page loads and a
        placeholder the build turns into inline-script hashes, and no source
        that would let other script run."""
        script_src = self._policy(self.PAGE)["script-src"]
        srcs = re.findall(r'<script\b[^>]*\bsrc="([^"]+)"', self.PAGE)
        assert len(srcs) >= 4
        assert script_src == srcs + [build.INLINE_SCRIPT_HASHES]
        for bad in ("'unsafe-inline'", "'unsafe-eval'", "*", "https:", "'self'"):
            assert bad not in script_src

    def test_inline_scripts_are_hashable_and_handlers_absent(self):
        """A hash covers only a bare <script>...</script> block, and the policy
        blocks inline event handlers, so the page may use neither another
        script-tag form nor on* attributes."""
        tags = re.findall(r"<script\b[^>]*>", self.PAGE)
        inline = [t for t in tags if "src=" not in t]
        assert inline and all(t == "<script>" for t in inline), inline
        markup = re.sub(r"<script\b[^>]*>.*?</script>", "", self.PAGE, flags=re.S)
        markup = re.sub(r"<!--.*?-->", "", markup, flags=re.S)
        assert not re.search(r"<[^>]*\son[a-z]+\s*=", markup, flags=re.I)
        assert "javascript:" not in markup.lower()

    def test_build_hashes_every_inline_script(self):
        import base64
        import hashlib

        rendered = build.render_page(self.PAGE)
        script_src = self._policy(rendered)["script-src"]
        blocks = re.findall(r"<script>(.*?)</script>", rendered, flags=re.S)
        expected = ["'sha256-" + base64.b64encode(hashlib.sha256(b.encode()).digest()).decode() + "'"
                    for b in blocks]
        assert len(expected) >= 3
        assert [s for s in script_src if s.startswith("'sha256-")] == expected
        assert build.INLINE_SCRIPT_HASHES not in rendered

    @pytest.mark.parametrize("end", ["</script >", "</SCRIPT>", "</script/>"])
    def test_a_script_end_tag_the_hash_cannot_follow_is_refused(self, end):
        """The browser ends a script at any of these spellings, the hashing
        regex only at `</script>`, so it would hash two scripts as one and
        the page would run neither while every test stayed green."""
        first = re.search(r"<script>(.*?)</script>", self.PAGE, flags=re.S)
        page = self.PAGE[:first.end() - len("</script>")] + end + self.PAGE[first.end():]
        with pytest.raises(build.ViewerPageMissing, match="inline script"):
            build.render_page(page)

    def test_a_script_tag_inside_an_inline_script_is_refused(self):
        page = self.PAGE.replace("<script>", "<script>/* <!--<script */", 1)
        with pytest.raises(build.ViewerPageMissing, match="inline script"):
            build.render_page(page)

    def test_rendering_cannot_fetch_other_hosts(self):
        """Rendered notes and agent answers can carry markup that fetches a URL
        with text in it. The sanitizer keeps HTML only and drops the legacy
        background attribute (DOMPurify's defaults keep <table background>
        and <svg><image href>), and the CSP confines what gets past it."""
        csp = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', self.PAGE)
        assert csp, "the page declares no Content-Security-Policy"
        policy = {d.split()[0]: d.split()[1:] for d in csp.group(1).split(";") if d.strip()}
        assert policy["img-src"] == ["'self'", "data:"]
        assert policy["connect-src"] == ["'self'"]
        for directive in ("media-src", "frame-src", "object-src"):
            assert policy[directive] == ["'none'"], directive
        assert re.search(r"USE_PROFILES:\s*\{\s*html:\s*true\s*\}", self.PAGE)
        forbid_attr = re.search(r"FORBID_ATTR:\s*\[([^\]]*)\]", self.PAGE).group(1)
        assert '"background"' in forbid_attr

    def test_vault_html_only_through_dompurify(self):
        """Note bodies are rendered as Markdown into innerHTML. Every innerHTML
        write must be DOMPurify.sanitize(...) output, so a note cannot inject
        script into a page that holds the whole vault."""
        writes = re.findall(r"\.innerHTML\s*=\s*([^;]+);", self.PAGE)
        assert writes, "no innerHTML write found; update this test if rendering moved"
        for rhs in writes:
            assert rhs.strip().startswith("DOMPurify.sanitize("), f"unsanitized innerHTML: {rhs.strip()}"
        assert not re.search(r"insertAdjacentHTML|outerHTML\s*=|document\.write", self.PAGE)
        # Opening a note must not fetch from third-party hosts.
        forbid = re.search(r"FORBID_TAGS:\s*\[([^\]]*)\]", self.PAGE).group(1)
        for tag in ("img", "iframe", "video", "audio", "object", "embed"):
            assert f'"{tag}"' in forbid, f"<{tag}> is not forbidden"

    def test_agent_answers_have_no_clickable_links(self):
        """An agent answer can be steered by a note it read; a link in it could
        carry vault text to another host behind harmless link text. The
        answer renderer must turn every <a> into plain text."""
        fn = re.search(r"function renderAnswer\(.*?\n  \}\n", self.PAGE, re.S)
        assert fn, "renderAnswer not found"
        body = fn.group(0)
        assert re.search(r'querySelectorAll\("a"\)', body)
        assert re.search(r"\.replaceWith\(document\.createTextNode\(", body)

    def test_citations_newer_than_the_page_are_not_struck_through(self):
        """The page's graph can predate notes the agent read from the index.
        An id the server's `cited` map knows must not be marked invented; only
        an id neither knows is, and only once the answer is final."""
        node = shutil.which("node")
        if node is None:
            pytest.skip("node not installed")
        fn = re.search(r"function citeState\(.*?\n  \}\n", self.PAGE, re.S)
        assert fn, "citeState not found"
        script = fn.group(0) + """
const label = id => ({ "notes/old.md": "Old note" })[id] || null;
const cited = { "notes/old.md": "Old note", "notes/new.md": "New note", "notes/fake.md": null };
const out = {};
for (const id of ["notes/old.md", "notes/new.md", "notes/fake.md"]) {
  out[id] = { final: citeState(id, label, cited, true), streaming: citeState(id, label, null, false),
              oldServer: citeState(id, label, null, true) };
}
process.stdout.write(JSON.stringify(out));
"""
        res = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
        assert res.returncode == 0, res.stderr
        out = json.loads(res.stdout)
        assert out["notes/old.md"]["final"]["cls"] == "" and out["notes/old.md"]["final"]["open"]
        assert out["notes/new.md"]["final"]["cls"] == " newer"
        assert "rebuild the site and reload" in out["notes/new.md"]["final"]["tip"]
        assert out["notes/fake.md"]["final"]["cls"] == " unknown"
        # Mid-stream nothing is struck through yet.
        assert out["notes/new.md"]["streaming"]["cls"] == " pending"
        # A server that sends no map keeps the old behaviour.
        assert out["notes/new.md"]["oldServer"]["cls"] == " unknown"
        # The final render passes the server's map; the stream handles the event.
        assert re.search(r"renderAnswer\(t\.answer, t\.sources, text, cited, true\)", self.PAGE)
        assert 'kind === "cited"' in self.PAGE


    def test_the_study_label_filters_learning_cards(self):
        """The sidebar's study chip is a tag label, not a directory: a card
        in notes/ or decisions/ matches it, and its type count is the number
        of cards while `notes` still counts every note."""
        node = shutil.which("node")
        if node is None:
            pytest.skip("node not installed")
        fns = []
        for name in ("nodeKind", "isStudy", "typeKinds", "nodeProjects", "filtersOn", "matchesFilters", "facetCounts"):
            m = re.search(rf"function {name}\(.*?\n  \}}\n", self.PAGE, re.S)
            assert m, f"{name} not found"
            fns.append(m.group(0))
        script = "\n".join(fns) + """
const nodes = [
  { id: "notes/card.md", type: "note", status: "active", tags: ["learning", "project:alpha"] },
  { id: "notes/plain.md", type: "note", status: "active", tags: ["project:alpha"] },
  { id: "decisions/learning.md", type: "note", status: "accepted", tags: ["learning"] },
  { id: "locking", type: "concept" },
];
const F = (type = []) => ({ type: new Set(type), project: new Set(), status: new Set(), tag: new Set() });
const ids = f => nodes.filter(n => matchesFilters(n, f)).map(n => n.id);
const counts = (f, facet, fn) => Object.fromEntries(facetCounts(nodes, f, facet, fn));
process.stdout.write(JSON.stringify({
  study: ids(F(["study"])),
  notes: ids(F(["notes"])),
  both: ids(F(["study", "notes"])),
  kinds: nodes.map(typeKinds),
  counts: counts(F(), "type", typeKinds),
}));
"""
        res = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
        assert res.returncode == 0, res.stderr
        out = json.loads(res.stdout)
        assert out["study"] == ["notes/card.md", "decisions/learning.md"]
        # A card still counts as a note; the label is additive.
        assert out["notes"] == ["notes/card.md", "notes/plain.md"]
        assert out["both"] == ["notes/card.md", "notes/plain.md", "decisions/learning.md"]
        assert out["counts"]["study"] == 2 and out["counts"]["notes"] == 2
        assert out["kinds"][0] == ["notes", "study"]

    def test_list_filters_by_type_status_and_tags(self):
        """The list filters by vault directory (a note's type), status and
        tags: values within a facet are alternatives, facets combine, every
        tag must match, and a facet's own counts ignore that facet."""
        node = shutil.which("node")
        if node is None:
            pytest.skip("node not installed")
        fns = []
        for name in ("nodeKind", "isStudy", "nodeProjects", "filtersOn", "matchesFilters", "facetCounts"):
            m = re.search(rf"function {name}\(.*?\n  \}}\n", self.PAGE, re.S)
            assert m, f"{name} not found"
            fns.append(m.group(0))
        script = "\n".join(fns) + """
const nodes = [
  { id: "ops/a.md", type: "note", status: "active", tags: ["security", "hub", "project:alpha"] },
  { id: "ops/b.md", type: "note", status: "final", tags: ["security", "project:beta"] },
  { id: "decisions/c.md", type: "note", status: "active", tags: ["hub", "project:alpha", "project:beta"] },
  { id: "papers/d.md", type: "note", status: "final", tags: [] },
  { id: "top.md", type: "note", status: "draft", tags: [] },
  { id: "locking", type: "concept" },
];
const F = (type = [], status = [], tag = [], project = []) =>
  ({ type: new Set(type), project: new Set(project), status: new Set(status), tag: new Set(tag) });
const ids = f => nodes.filter(n => matchesFilters(n, f)).map(n => n.id);
const counts = (f, facet, fn) => Object.fromEntries(facetCounts(nodes, f, facet, fn));
process.stdout.write(JSON.stringify({
  kinds: nodes.map(nodeKind),
  none: ids(F()), on: [filtersOn(F()), filtersOn(F([], [], ["hub"]))],
  orWithin: ids(F(["ops", "decisions"])),
  andAcross: ids(F(["ops"], ["active"])),
  allTags: ids(F([], [], ["security", "hub"])),
  concepts: ids(F(["concepts"])),
  conceptsHaveNoStatus: ids(F(["concepts"], ["active"])),
  typeCounts: counts(F(["ops"], ["active"]), "type", nodeKind),
  statusCounts: counts(F(["ops"], ["active"]), "status", n => n.status),
  projects: nodes.map(nodeProjects),
  projectOr: ids(F([], [], [], ["alpha"])),
  projectTwo: ids(F([], [], [], ["alpha", "beta"])),
  projectAndType: ids(F(["ops"], [], [], ["beta"])),
  projectOn: filtersOn(F([], [], [], ["alpha"])),
  projectCounts: counts(F([], ["active"], [], ["alpha"]), "project", nodeProjects),
}));
"""
        res = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
        assert res.returncode == 0, res.stderr
        out = json.loads(res.stdout)
        assert out["kinds"] == ["ops", "ops", "decisions", "papers", "notes", "concepts"]
        assert len(out["none"]) == 6 and out["on"] == [False, True]
        assert out["orWithin"] == ["ops/a.md", "ops/b.md", "decisions/c.md"]
        assert out["andAcross"] == ["ops/a.md"]
        assert out["allTags"] == ["ops/a.md"]
        assert out["concepts"] == ["locking"]
        assert out["conceptsHaveNoStatus"] == []
        # Type counts apply the status filter but not the type filter, and
        # status counts the reverse, so each chip shows what selecting it gives.
        assert out["typeCounts"] == {"ops": 1, "decisions": 1}
        assert out["statusCounts"] == {"active": 1, "final": 1}
        # Projects come from project:<repo> tags; a note can be in several.
        assert out["projects"] == [["alpha"], ["beta"], ["alpha", "beta"], [], [], []]
        assert out["projectOr"] == ["ops/a.md", "decisions/c.md"]
        # Two projects selected: a note in either one matches, not only one in both.
        assert out["projectTwo"] == ["ops/a.md", "ops/b.md", "decisions/c.md"]
        assert out["projectAndType"] == ["ops/b.md"]
        assert out["projectOn"] is True
        # A note in two projects counts for both; the project filter itself is skipped.
        assert out["projectCounts"] == {"alpha": 2, "beta": 1}

    def test_tag_suggestions_leave_out_project_tags(self):
        """project:<repo> tags have their own chips (alternatives), while a tag
        filter needs every tag; offering them as tags would give the same
        selection two meanings."""
        node = shutil.which("node")
        if node is None:
            pytest.skip("node not installed")
        m = re.search(r"function tagCountsOf\(.*?\n  \}\n", self.PAGE, re.S)
        assert m, "tagCountsOf not found"
        assert "tagCountsOf(nodes)" in self.PAGE
        script = m.group(0) + """
const nodes = [
  { id: "a", tags: ["security", "project:alpha"] },
  { id: "b", tags: ["security", "hub", "project:beta"] },
  { id: "c" },
];
process.stdout.write(JSON.stringify([...tagCountsOf(nodes)]));
"""
        res = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
        assert res.returncode == 0, res.stderr
        assert json.loads(res.stdout) == [["security", 2], ["hub", 1]]

    def test_project_tags_filter_by_project_in_the_panel_and_the_hash(self):
        """A project:<repo> tag is filtered through the project chips: the
        panel's tag button toggles that project, and an older #tag=project:x
        link maps to the project filter."""
        node = shutil.which("node")
        if node is None:
            pytest.skip("node not installed")
        fns = []
        for name in ("projectOfTag", "hashFilter"):
            m = re.search(rf"function {name}\(.*?\n  \}}\n", self.PAGE, re.S)
            assert m, f"{name} not found"
            fns.append(m.group(0))
        script = "\n".join(fns) + """
process.stdout.write(JSON.stringify({
  tag: [projectOfTag("project:alpha"), projectOfTag("security"), projectOfTag("project:")],
  hash: [hashFilter("tag", "project:alpha"), hashFilter("tag", "hub"),
         hashFilter("project", "alpha"), hashFilter("type", "ops")],
}));
"""
        res = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
        assert res.returncode == 0, res.stderr
        out = json.loads(res.stdout)
        assert out["tag"] == ["alpha", None, ""]
        assert out["hash"] == [["project", "alpha"], ["tag", "hub"], ["project", "alpha"], ["type", "ops"]]
        # The panel button and readHash use them.
        assert "const p = projectOfTag(t);" in self.PAGE and 'toggle("project", p)' in self.PAGE
        assert "hashFilter(facet, v)" in self.PAGE

    _RESIZER_HARNESS = """
const L = {}, store = {}, props = {}; let container = 1000, frames = [], captured = false;
let attrWrites = 0;
const handleClasses = new Set(), bodyClasses = new Set();
const cls = s => ({ add: c => s.add(c), remove: c => s.delete(c) });
const handle = { parentElement: { get clientWidth() { return container; } }, classList: cls(handleClasses),
  addEventListener(t, f) { L[t] = f; }, setAttribute() { attrWrites++; },
  setPointerCapture() { if (store.__throwCapture) throw new Error("no such pointer"); captured = true; }, releasePointerCapture() { captured = false; },
  hasPointerCapture() { return captured; } };
const window = { innerWidth: 1000, addEventListener(t, f) { L["win:" + t] = f; } };
const document = { getElementById: () => handle, body: { classList: cls(bodyClasses) },
  documentElement: { style: { setProperty(k, v) { props[k] = v; } } } };
const localStorage = { getItem(k) { if (store.__throw) throw new Error("blocked"); return k in store ? store[k] : null; },
  setItem(k, v) { if (store.__throw) throw new Error("blocked"); store[k] = v; } };
const requestAnimationFrame = f => { frames.push(f); return frames.length; };
const cancelAnimationFrame = () => { frames = []; };
const flush = () => { const f = frames; frames = []; f.forEach(x => x()); };
const ev = (x, y) => ({ pointerId: 1, button: 0, clientX: x, preventDefault() {}, ...y });
const width = () => props["--detail-w"];
"""

    def _run_resizer(self, steps: str, store: dict | None = None) -> dict:
        node = shutil.which("node")
        if node is None:
            pytest.skip("node not installed")
        m = re.search(r"\(function \(\) \{\n    const handle = document\.getElementById\(\"detail-resize\"\).*?\n  \}\)\(\);\n",
                      self.PAGE, re.S)
        assert m, "the panel resize block not found"
        seed = "".join(f"store[{k!r}] = {json.dumps(v)};" for k, v in (store or {}).items())
        script = (self._RESIZER_HARNESS
                  + seed + "\n" + m.group(0)
                  + "\nconst out = {};\n" + steps + "\nprocess.stdout.write(JSON.stringify(out));\n")
        res = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
        assert res.returncode == 0, res.stderr
        return json.loads(res.stdout)

    def test_a_cancelled_panel_drag_restores_the_width_and_saves_nothing(self):
        """pointercancel means the gesture never happened: the panel goes back
        to its width at pointerdown and nothing is written to localStorage."""
        out = self._run_resizer("""
L.pointerdown(ev(500));
L.pointermove(ev(400)); flush();
out.mid = width();
L.pointercancel(ev(400));
out.after = width(); out.saved = store["schist-viewer-detail-width"] ?? null;
L.pointerdown(ev(500));
L.pointermove(ev(300)); flush();
L.pointerup(ev(300));
out.up = width(); out.upSaved = store["schist-viewer-detail-width"];
""")
        assert out["mid"] == "420px"
        assert out["after"] == "320px" and out["saved"] is None
        # A normal release still keeps the dragged width.
        assert out["up"] == "520px" and out["upSaved"] == "520"

    def test_panel_regains_its_preferred_width_when_the_window_widens(self):
        """Narrowing the window clamps the panel; widening it again brings
        back the width the user chose, not the clamped one."""
        out = self._run_resizer("""
L.pointerdown(ev(500)); L.pointermove(ev(320)); flush(); L.pointerup(ev(320));
out.chosen = width();
container = 500; L["win:resize"](); out.narrow = width();
container = 1000; L["win:resize"](); out.wide = width();
out.saved = store["schist-viewer-detail-width"];
container = 500; L["win:resize"](); L.pointerdown(ev(500)); L.pointercancel(ev(500));
container = 1000; L["win:resize"](); out.afterCancel = width();
""")
        assert out["chosen"] == "500px"
        assert out["narrow"] == "400px"
        assert out["wide"] == "500px"
        # The saved width is the chosen one, so a reload also gets it back.
        assert out["saved"] == "500"
        assert out["afterCancel"] == "500px"

    def test_a_key_press_that_changes_nothing_keeps_the_chosen_width(self):
        """In a narrowed window ArrowLeft at the widest width changes nothing,
        so it must not store the clamped width as the user's choice."""
        out = self._run_resizer("""
L.pointerdown(ev(500)); L.pointermove(ev(320)); flush(); L.pointerup(ev(320));
container = 500; L["win:resize"](); out.narrow = width();
L.keydown({ key: "ArrowLeft", preventDefault() {} });
out.afterKey = width(); out.saved = store["schist-viewer-detail-width"];
container = 1000; L["win:resize"](); out.wide = width();
L.keydown({ key: "ArrowRight", preventDefault() {} });
out.narrower = width(); out.narrowerSaved = store["schist-viewer-detail-width"];
""")
        assert out["narrow"] == "400px" and out["afterKey"] == "400px"
        assert out["saved"] == "500" and out["wide"] == "500px"
        # A key press that does change the width is still a choice.
        assert out["narrower"] == "480px" and out["narrowerSaved"] == "480"

    def test_dragging_back_to_the_start_width_is_not_a_choice(self):
        out = self._run_resizer("""
L.pointerdown(ev(500)); L.pointermove(ev(320)); flush(); L.pointerup(ev(320));
container = 500; L["win:resize"]();
L.pointerdown(ev(500)); L.pointermove(ev(450)); flush(); L.pointermove(ev(500)); flush(); L.pointerup(ev(500));
out.after = width(); out.saved = store["schist-viewer-detail-width"];
container = 1000; L["win:resize"](); out.wide = width();
""")
        assert out["after"] == "400px" and out["saved"] == "500" and out["wide"] == "500px"

    def test_cancelling_a_drag_after_the_window_widened_shows_the_chosen_width(self):
        out = self._run_resizer("""
L.pointerdown(ev(500)); L.pointermove(ev(320)); flush(); L.pointerup(ev(320));
container = 500; L["win:resize"](); out.narrow = width();
L.pointerdown(ev(500)); L.pointermove(ev(450)); flush();
container = 1000; L["win:resize"]();
L.pointercancel(ev(450));
out.after = width(); out.saved = store["schist-viewer-detail-width"];
""")
        assert out["narrow"] == "400px"
        assert out["after"] == "500px" and out["saved"] == "500"

    def test_panel_starts_from_the_saved_width_clamped_to_the_window(self):
        out = self._run_resizer("out.w = width();", store={"schist-viewer-detail-width": "900"})
        assert out["w"] == "800px"

    def test_clicking_the_panel_handle_keeps_the_chosen_width(self):
        """A click that never moves must not store the clamped on-screen width
        as the user's choice."""
        out = self._run_resizer("""
L.pointerdown(ev(500)); L.pointermove(ev(320)); flush(); L.pointerup(ev(320));
container = 500; L["win:resize"]();
L.pointerdown(ev(500)); L.pointerup(ev(500));
out.clicked = width(); out.saved = store["schist-viewer-detail-width"];
container = 1000; L["win:resize"](); out.wide = width();
""")
        assert out["clicked"] == "400px"
        assert out["saved"] == "500" and out["wide"] == "500px"

    def test_losing_pointer_capture_ends_the_panel_drag_like_a_cancel(self):
        """When the browser drops capture before pointerup or pointercancel
        arrives, the drag must still end: width restored, nothing stored,
        and the handle no longer in its dragging state."""
        out = self._run_resizer("""
L.pointerdown(ev(500)); L.pointermove(ev(400)); flush();
captured = false;
L.lostpointercapture(ev(400));
out.width = width(); out.saved = store["schist-viewer-detail-width"] ?? null;
out.dragging = handleClasses.has("dragging"); out.bodyLocked = bodyClasses.has("resizing-detail");
// A normal release is followed by lostpointercapture, which must change nothing.
L.pointerdown(ev(500)); L.pointermove(ev(300)); flush(); L.pointerup(ev(300)); captured = false;
L.lostpointercapture(ev(300));
out.up = width(); out.upSaved = store["schist-viewer-detail-width"];
""")
        assert out["width"] == "320px" and out["saved"] is None
        assert out["dragging"] is False and out["bodyLocked"] is False
        assert out["up"] == "520px" and out["upSaved"] == "520"

    def test_a_window_resize_during_a_panel_drag_does_not_break_the_drag(self):
        out = self._run_resizer("""
L.pointerdown(ev(500)); L.pointermove(ev(300)); flush();
container = 600; L["win:resize"]();
L.pointerup(ev(300));
out.width = width(); out.saved = store["schist-viewer-detail-width"];
""")
        # The release applies the dragged width, clamped to the window as it is then.
        assert out["width"] == "480px" and out["saved"] == "480"

    def test_the_panel_works_when_local_storage_is_blocked(self):
        out = self._run_resizer("""
out.start = width();
L.pointerdown(ev(500)); L.pointermove(ev(400)); flush(); L.pointerup(ev(400));
out.dragged = width();
L.dblclick(); out.reset = width();
""", store={"__throw": True})
        assert out == {"start": "320px", "dragged": "420px", "reset": "320px"}

    @pytest.mark.parametrize("saved,expected", [
        ("abc", "320px"), ("-5", "320px"), ("0", "320px"), ("", "320px"),
        ("1e9", "280px"), ("99999999", "800px"),
    ])
    def test_a_bad_saved_panel_width_is_ignored_or_clamped(self, saved, expected):
        out = self._run_resizer("out.w = width();", store={"schist-viewer-detail-width": saved})
        assert out["w"] == expected

    def test_a_failed_pointer_capture_does_not_start_a_panel_drag(self):
        """setPointerCapture throws for a pointer that is already gone; the
        handle must not be left in its dragging state, and a later release
        must not store a width."""
        out = self._run_resizer("""
try { L.pointerdown(ev(500)); out.threw = false; } catch { out.threw = true; }
out.dragging = handleClasses.has("dragging"); out.bodyLocked = bodyClasses.has("resizing-detail");
const before = attrWrites;
L.pointerup(ev(500)); L.lostpointercapture(ev(500));
out.endRan = attrWrites !== before;
out.saved = store["schist-viewer-detail-width"] ?? null; out.width = width();
""", store={"__throwCapture": True})
        # The release must not run the end-of-drag work for a drag that never started.
        assert out == {"threw": True, "dragging": False, "bodyLocked": False, "endRan": False,
                       "saved": None, "width": "320px"}

    def test_other_pointers_leave_the_active_panel_drag_alone(self):
        out = self._run_resizer("""
L.pointerdown(ev(500)); L.pointermove(ev(450)); flush();
const other = ev(700, {pointerId: 2});
L.pointerdown(other); L.pointermove(other); L.pointerup(other); L.pointercancel(other);
L.lostpointercapture(other);
out.dragging = handleClasses.has("dragging");
L.pointerup(ev(450)); out.saved = store["schist-viewer-detail-width"];
""")
        assert out == {"dragging": True, "saved": "370"}

    def test_filter_controls_are_accessible_and_restored_from_the_url(self):
        assert 'b.setAttribute("aria-pressed"' in self.PAGE
        assert 'role="group" aria-labelledby="type-label"' in self.PAGE
        assert 'x.setAttribute("aria-label", `Remove tag filter ${t}`)' in self.PAGE
        assert '<label for="tag-input">' in self.PAGE
        # Filters round-trip through the hash, and only known values come back.
        assert re.search(r"function readHash\(\)", self.PAGE) and re.search(r"function writeHash\(\)", self.PAGE)
        assert "history.replaceState(" in self.PAGE
        known = re.search(r"const known = \{(.*?)\};", self.PAGE, re.S)
        assert known, "readHash validation not found"
        for check in ("tag: tagCounts.has(v)", "type: typeOrder.includes(v)",
                      "project: projectOrder.includes(v)", "status: statusOrder.includes(v)"):
            assert check in known.group(1), check
        assert 'role="group" aria-labelledby="project-label"' in self.PAGE

    def test_page_reads_only_fields_the_builder_writes(self, vault_db):
        graph = build.build_graph(vault_db)
        search = build.build_search_index(vault_db)
        node_keys = set().union(*(n.keys() for n in graph["nodes"]))
        store_keys = set().union(*(v.keys() for v in search["store"].values()))
        link_keys = set().union(*(link.keys() for link in graph["links"]))

        node_reads = _page_reads(self.PAGE, ("n", "d", "node", "peer")) - _D3_FIELDS
        store_reads = _page_reads(self.PAGE, ("meta",))
        link_reads = _page_reads(self.PAGE, ("l",))
        # Non-empty, so a renamed variable cannot make the subset checks vacuous.
        assert {"label", "type"} <= node_reads
        assert "body" in store_reads
        assert "type" in link_reads
        assert node_reads <= node_keys, node_reads - node_keys
        assert store_reads <= store_keys, store_reads - store_keys
        assert link_reads <= link_keys, link_reads - link_keys

    def test_page_reads_the_keys_the_builder_writes(self):
        assert 'fetch("graph.json")' in self.PAGE
        assert 'fetch("search-index.json")' in self.PAGE
        assert re.search(r"const\s*\{\s*nodes,\s*links\s*\}\s*=\s*graphData", self.PAGE)
        assert re.search(r"const\s*\{\s*documents,\s*store\s*\}\s*=\s*searchData", self.PAGE)

    def test_page_node_types_match_builder_node_types(self, vault_db):
        page_types = set(re.findall(r'\.type === "(\w+)"', self.PAGE))
        graph_types = {n["type"] for n in build.build_graph(vault_db)["nodes"]}
        assert graph_types == {"note", "concept"}
        assert page_types == graph_types

    def test_built_files_satisfy_the_page(self, tmp_path, vault_db):
        out = tmp_path / "site"
        build.write_site(_persist(vault_db, tmp_path / "schist.db"), out)
        graph = json.loads((out / "graph.json").read_text(encoding="utf-8"))
        search = json.loads((out / "search-index.json").read_text(encoding="utf-8"))

        assert set(graph) == {"nodes", "links"}
        assert set(search) == {"documents", "store"}
        ids = {n["id"] for n in graph["nodes"]}
        for link in graph["links"]:
            assert link["source"] in ids and link["target"] in ids
        # The detail panel looks up note metadata by node id in `store`.
        note_ids = {n["id"] for n in graph["nodes"] if n["type"] == "note"}
        assert set(search["store"]) == note_ids
        assert {d["id"] for d in search["documents"]} == note_ids
        assert (out / "index.html").is_file()

    def test_missing_page_raises_before_writing(self, tmp_path, vault_db, monkeypatch):
        monkeypatch.setattr(build, "INDEX_HTML", tmp_path / "absent.html")
        with pytest.raises(build.ViewerPageMissing, match="Reinstall the CLI"):
            build.write_site(_persist(vault_db, tmp_path / "schist.db"), tmp_path / "site")
        assert not (tmp_path / "site").exists()

    def test_page_without_the_csp_placeholder_raises_before_writing(
            self, tmp_path, vault_db, monkeypatch):
        page = tmp_path / "index.html"
        page.write_text("<!doctype html><script>x()</script>", encoding="utf-8")
        monkeypatch.setattr(build, "INDEX_HTML", page)
        with pytest.raises(build.ViewerPageMissing, match="placeholder"):
            build.write_site(_persist(vault_db, tmp_path / "schist.db"), tmp_path / "site")
        assert not (tmp_path / "site").exists()

    def test_built_page_has_its_inline_script_hashes(self, tmp_path, vault_db):
        out = tmp_path / "site"
        build.write_site(_persist(vault_db, tmp_path / "schist.db"), out)
        page = (out / "index.html").read_text(encoding="utf-8")
        assert build.INLINE_SCRIPT_HASHES not in page
        assert page == build.render_page(build.INDEX_HTML.read_text(encoding="utf-8"))

    def test_output_is_ascii(self, tmp_path, vault_db, capsys):
        build.write_site(_persist(vault_db, tmp_path / "schist.db"), tmp_path / "site")
        out = capsys.readouterr().out
        assert "skipped" in out and out.isascii()


# ---------------------------------------------------------------------------
# `schist build` and the repo-root shim produce the same site
# ---------------------------------------------------------------------------


def _vault(root: Path) -> Path:
    (root / "notes").mkdir(parents=True)
    (root / "concepts").mkdir()
    (root / "notes" / "2026-04-16-hello.md").write_text(
        "---\ntitle: Hello\ndate: 2026-04-16\ntags: [smoke]\nstatus: draft\n"
        "concepts: [ingestion]\n---\n\nBody.\n\n## Connections\n"
        "- extends: concepts/ingestion.md\n",
        encoding="utf-8",
    )
    (root / "concepts" / "ingestion.md").write_text(
        "---\nconcept: ingestion\ntitle: Ingestion\n---\n\nMarkdown to SQLite.\n",
        encoding="utf-8",
    )
    return root


class TestSchistBuildCommand:
    def _run(self, *argv: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, *argv], capture_output=True, text=True, check=True
        )

    def test_schist_build_writes_a_site_the_page_can_render(self, tmp_path):
        vault = _vault(tmp_path / "vault")
        out = tmp_path / "site"
        self._run("-m", "schist", "--vault", str(vault), "build", "--out", str(out))

        graph = json.loads((out / "graph.json").read_text(encoding="utf-8"))
        search = json.loads((out / "search-index.json").read_text(encoding="utf-8"))
        assert set(graph) == {"nodes", "links"}
        assert {n["type"] for n in graph["nodes"]} == {"note", "concept"}
        # The concepts/ingestion.md target arrives as the bare concept slug.
        assert {
            "source": "notes/2026-04-16-hello.md",
            "target": "ingestion",
            "type": "extends",
            "context": "",
        } in graph["links"]
        assert list(search["store"]) == ["notes/2026-04-16-hello.md"]
        assert (out / "index.html").read_text(encoding="utf-8") == build.render_page(
            build.INDEX_HTML.read_text(encoding="utf-8"))

    @pytest.mark.parametrize('change', ['edit', 'delete', 'add', 'commit', 'skipped', 'missing stamp'])
    def test_strict_freshness_checks_actual_inputs(self, tmp_path, change):
        vault = _vault(tmp_path / 'vault')
        fresh = tmp_path / 'fresh'
        cmd = [sys.executable, '-m', 'schist', '--vault', str(vault), 'build']
        # A non-indexed README and git history are irrelevant.
        subprocess.run(['git', 'init', '-q', str(vault)], check=True)
        subprocess.run(['git', '-C', str(vault), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(vault), '-c', 'user.name=Tester', '-c', 'user.email=test@example.org',
                        'commit', '-qm', 'seed'], check=True)
        (vault / 'README.md').write_text('support')
        subprocess.run(cmd + ['--out', str(fresh), '--require-fresh'], check=True)
        note = next((vault / 'notes').glob('*.md'))
        if change == 'edit':
            note.write_text(note.read_text() + 'different text')
        elif change == 'delete':
            note.unlink()
        elif change == 'add':
            (vault / 'notes/new.md').write_text('new note')
        elif change == 'commit':
            note.write_text(note.read_text() + 'changed and committed')
            subprocess.run(['git', '-C', str(vault), '-c', 'user.name=Tester', '-c', 'user.email=test@example.org',
                            'commit', '-qam', 'change without hook'], check=True)
        elif change == 'skipped':
            (vault / 'notes/invalid.md').write_bytes(b'\xff')
        else:
            (vault / '.schist/schist.db.ingested-head').unlink()
        strict = tmp_path / 'strict'
        blocked = subprocess.run(cmd + ['--out', str(strict), '--require-fresh'],
                                 capture_output=True, text=True)
        assert blocked.returncode and ('may differ' in blocked.stderr or 'cannot verify' in blocked.stderr)
        assert not strict.exists()
        permissive = subprocess.run(cmd + ['--out', str(strict)], capture_output=True, text=True)
        assert permissive.returncode == 0
        if change != 'missing stamp':
            assert 'may differ' in permissive.stderr
        assert 'Ingested:' not in permissive.stdout  # normal build used only the existing index
        assert (strict / 'index.html').exists()

    def test_schist_build_missing_page_is_one_error_line(self, tmp_path):
        """A broken install prints `Error: ...` and exits 1, not a traceback (#603)."""
        vault = _vault(tmp_path / "vault")
        code = (
            "import sys, pathlib\n"
            "import schist.viewer.build as b\n"
            "b.INDEX_HTML = pathlib.Path(sys.argv[1])\n"
            "sys.argv = ['schist', '--vault', sys.argv[2], 'build', '--out', sys.argv[3]]\n"
            "from schist.__main__ import main\n"
            "main()\n"
        )
        r = subprocess.run(
            [sys.executable, "-c", code, str(tmp_path / "absent.html"), str(vault), str(tmp_path / "site")],
            capture_output=True, text=True,
        )
        assert r.returncode == 1
        assert r.stderr.startswith("Error: viewer page not found")
        assert "Traceback" not in r.stderr

    def test_schist_build_default_out_is_vault_data_dir(self, tmp_path):
        vault = _vault(tmp_path / "vault")
        self._run("-m", "schist", "--vault", str(vault), "build")
        assert (vault / ".schist" / "data" / "index.html").is_file()

    def test_repo_shim_ignores_an_installed_schist_of_another_version(self, tmp_path):
        """An older `schist` without `schist.viewer` first on the path must not
        stop the shim: it loads the checkout's builder by file path. `-S` keeps
        site-packages (and an editable install's import hook) out of the way,
        so only the fake package can answer `import schist`."""
        vault = _vault(tmp_path / "vault")
        self._run("-m", "schist", "--vault", str(vault), "build", "--out", str(tmp_path / "cli"))
        old = tmp_path / "old-install" / "schist"
        old.mkdir(parents=True)
        (old / "__init__.py").write_text("", encoding="utf-8")
        out = tmp_path / "shim"
        subprocess.run(
            [sys.executable, "-S", str(REPO_ROOT / "viewer" / "build.py"),
             "--db", str(vault / ".schist" / "schist.db"), "--out", str(out)],
            capture_output=True, text=True, check=True,
            env={**os.environ, "PYTHONPATH": str(old.parent)},
        )
        assert (out / "index.html").read_text(encoding="utf-8") == build.render_page(
            build.INDEX_HTML.read_text(encoding="utf-8"))

    def test_copied_page_is_writable_when_installed_page_is_not(self, tmp_path, vault_db, monkeypatch):
        page = tmp_path / "installed" / "index.html"
        page.parent.mkdir()
        page.write_text(
            '<!doctype html><meta http-equiv="Content-Security-Policy" '
            'content="script-src \'inline-script-hashes\'" />', encoding="utf-8")
        page.chmod(0o444)
        if os.access(page, os.W_OK):
            pytest.skip("running with permissions that ignore modes")
        monkeypatch.setattr(build, "INDEX_HTML", page)
        db = _persist(vault_db, tmp_path / "schist.db")
        build.write_site(db, tmp_path / "site")
        build.write_site(db, tmp_path / "site")  # second build overwrites the copy
        assert os.access(tmp_path / "site" / "index.html", os.W_OK)

    def test_repo_shim_matches_schist_build(self, tmp_path):
        vault = _vault(tmp_path / "vault")
        via_cli, via_shim = tmp_path / "cli", tmp_path / "shim"
        self._run("-m", "schist", "--vault", str(vault), "build", "--out", str(via_cli))
        db = vault / ".schist" / "schist.db"
        self._run(str(REPO_ROOT / "viewer" / "build.py"), "--db", str(db), "--out", str(via_shim))
        for name in ("graph.json", "search-index.json", "index.html"):
            assert (via_shim / name).read_bytes() == (via_cli / name).read_bytes()


class TestBuildOutputEncoding:
    """#991: `python -m schist.viewer.build` must not abort when stdout cannot
    encode a character in the --out path it reports."""

    def test_module_entry_point_escapes_unencodable_out_path(self, tmp_path):
        import os
        import subprocess
        import sys
        from pathlib import Path

        import schist

        db = tmp_path / "schist.db"
        schema = Path(schist.__file__).parent / "schema.sql"
        conn = sqlite3.connect(db)
        conn.executescript(schema.read_text(encoding="utf-8"))
        conn.commit()
        conn.close()

        out_dir = tmp_path / "caf\u00e9"
        # LC_ALL=C alone does not reproduce: Python 3.7+ coerces a C locale to
        # UTF-8, so coercion and UTF-8 mode are switched off and stdout is
        # pinned to ASCII.
        env = {
            "PATH": os.environ["PATH"],
            "LC_ALL": "C",
            "LANG": "C",
            "PYTHONCOERCECLOCALE": "0",
            "PYTHONUTF8": "0",
            "PYTHONIOENCODING": "ascii",
            "PYTHONPATH": str(Path(schist.__file__).resolve().parents[1]),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        res = subprocess.run(
            [sys.executable, "-m", "schist.viewer.build",
             "--db", str(db), "--out", str(out_dir)],
            env=env, capture_output=True,
        )
        assert res.returncode == 0, res.stderr
        out = res.stdout.decode("ascii")
        assert "index.html" in out and "caf\\" in out
        assert (out_dir / "index.html").is_file()
