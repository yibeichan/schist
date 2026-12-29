# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for schist.commands.add and schist.commands.link.

These CLI write paths had zero coverage, which let three disk/DB parity gaps
with the MCP server slip in:

- #399: `add` wrote raw `#`-tags and mixed-case/spaced concept slugs to disk
  while ingest normalized them on read, so on-disk frontmatter and the indexed
  DB always diverged.
- #397: `link` accepted any connection type, bypassing the controlled
  vocabulary the MCP `add_connection` enforces since #304 — the root cause of
  #363 (notes made un-editable via `update_note`).

The second parity batch (#405–#407) closed the same class of gap for the
remaining write-side guards: line-boundary injection through `link`'s
target/context (MCP #398), same-day same-title silent overwrite in `add`
(MCP collision suffix), and unvalidated `--status` (MCP #276).

git_ops.commit is patched out so these tests exercise the pure write/validate
behavior without spawning real git or its hooks.
"""

import contextlib
import os
import shutil
import subprocess
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from schist import commands, git_ops, markdown_io
from schist.ingest import scan_note_connections


def _add_args(title, *, body="body", tags=None, concepts=None, file_ref=None,
              status="draft", directory="notes") -> Namespace:
    return Namespace(
        title=title, body=body, tags=tags, concepts=concepts,
        file_ref=file_ref, status=status, directory=directory,
    )


def _add_concept_args(slug="stable-concept", *, title="Stable Concept",
                      body="definition", tags=None) -> Namespace:
    return Namespace(slug=slug, title=title, body=body, tags=tags)


def _link_args(source, target, link_type, context=None) -> Namespace:
    return Namespace(source=source, target=target, link_type=link_type, context=context)


def _written_frontmatter(vault: Path) -> dict:
    md_files = list((vault / "notes").glob("*.md"))
    assert len(md_files) == 1, f"expected exactly one note, got {md_files}"
    return markdown_io.read_note(str(md_files[0]))["frontmatter"]


class TestAddNormalization:
    def test_strips_hash_prefix_from_tags(self, tmp_path, capsys):
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.add(
                _add_args("Note", tags="#fmri, #hmm"),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        capsys.readouterr()
        # On-disk frontmatter must match what ingest._normalize_tag stores.
        assert _written_frontmatter(tmp_path)["tags"] == ["fmri", "hmm"]

    def test_normalizes_concept_slugs(self, tmp_path, capsys):
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.add(
                _add_args("Note", concepts="Hidden Markov Model, Predictive Coding"),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        capsys.readouterr()
        assert _written_frontmatter(tmp_path)["concepts"] == [
            "hidden-markov-model", "predictive-coding",
        ]

    @pytest.mark.parametrize("flag, value", [
        ("tags", "#"), ("tags", ",,"), ("concepts", ",,"), ("concepts", " , "),
    ])
    def test_rejects_value_that_normalizes_to_nothing(
        self, tmp_path, capsys, flag, value,
    ):
        # create_note refuses tags that normalize to empty; the CLI must not
        # write `tags: []` / `concepts: []` and exit 0.
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            with pytest.raises(SystemExit) as exc:
                commands.add(
                    _add_args("Note", **{flag: value}),
                    str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
                )
        assert exc.value.code == 1
        assert f"--{flag}" in capsys.readouterr().err
        # Refused before anything is created: no note, and no directory made
        # for it (the vault root stays empty).
        assert list(tmp_path.iterdir()) == []

    def test_concepts_do_not_change_the_filename(self, tmp_path, capsys):
        # `--concepts` is normalized before the filename is built; the title
        # slug must still name the file.
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.add(
                _add_args("Agent note", concepts="Locking"),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        names = [p.name for p in (tmp_path / "notes").glob("*.md")]
        assert len(names) == 1 and names[0].endswith("-agent-note.md"), names

    def test_drops_empty_tags_and_concepts(self, tmp_path, capsys):
        # A trailing comma or a bare "#" must not produce an empty entry that
        # ingest would normalize to "" and drop, re-creating the skew.
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.add(
                _add_args("Note", tags="fmri, , #", concepts="Foo, ,"),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        capsys.readouterr()
        fm = _written_frontmatter(tmp_path)
        assert fm["tags"] == ["fmri"]
        assert fm["concepts"] == ["foo"]


class TestAddConcept:
    def test_writes_stable_concept_shape(self, tmp_path, capsys):
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.add_concept(
                _add_concept_args(tags="#Graph, reference "),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        assert capsys.readouterr().out.strip() == "concepts/stable-concept.md"
        concept_path = tmp_path / "concepts" / "stable-concept.md"
        note = markdown_io.read_note(str(concept_path))
        assert note["frontmatter"] == {
            "title": "Stable Concept",
            "tags": ["Graph", "reference"],
        }
        assert note["body"] == "definition"

    @pytest.mark.parametrize("tags", ["#", ",,", " , # ", "a,#", "a,,b", "a,"])
    def test_rejects_tags_when_any_normalizes_to_empty(self, tmp_path, capsys, tags):
        # Parity with MCP create_concept: a --tags value the user meant as a
        # tag must not be written as an empty `tags: []` with exit 0.
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            with pytest.raises(SystemExit) as exc:
                commands.add_concept(
                    _add_concept_args(tags=tags),
                    str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
                )
        assert exc.value.code == 1
        assert "tags must be a list of non-empty tags" in capsys.readouterr().err
        # No note and no `concepts/` directory made for it.
        assert list(tmp_path.iterdir()) == []

    @pytest.mark.parametrize("slug", [
        "Stable Concept", "stable_concept", "../stable", "", "é",
        # Degenerate hyphen slugs: parity with MCP create_concept, which the
        # old permissive [a-z0-9-]+ let through.
        "-", "--", "-foo", "foo-", "a--b",
    ])
    def test_rejects_noncanonical_slug(self, tmp_path, capsys, slug):
        with pytest.raises(SystemExit) as exc:
            commands.add_concept(
                _add_concept_args(slug=slug),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        assert exc.value.code == 1
        assert "[a-z0-9]+(-[a-z0-9]+)*" in capsys.readouterr().err
        assert not (tmp_path / "concepts").exists()

    def test_rejects_over_long_slug(self, tmp_path, capsys):
        with pytest.raises(SystemExit) as exc:
            commands.add_concept(
                _add_concept_args(slug="a" * 201),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        assert exc.value.code == 1
        assert "at most 200 characters" in capsys.readouterr().err
        assert not (tmp_path / "concepts").exists()

    def test_rejects_connections_section(self, tmp_path, capsys):
        with pytest.raises(SystemExit):
            commands.add_concept(
                _add_concept_args(
                    body="definition\n\n## Connections\n\n- extends: concepts/other",
                ),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        assert "cannot contain" in capsys.readouterr().err
        assert not (tmp_path / "concepts").exists()

    def test_accepts_fenced_connections_example(self, tmp_path, capsys):
        """A `## Connections` shown inside a fenced code block yields no edges
        (same rule as ingest.parse_connections), so a concept may show one."""
        body = (
            "definition\n\nExample:\n\n```markdown\n## Connections\n\n"
            "- extends: concepts/other\n```"
        )
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.add_concept(
                _add_concept_args(body=body),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        assert "cannot contain" not in capsys.readouterr().err
        note = markdown_io.read_note(str(tmp_path / "concepts" / "stable-concept.md"))
        assert note["body"] == body

    @pytest.mark.parametrize("body", [
        "definition\n\n## Connections\n\n- extends: concepts/other",
        "definition\n\n```\ncode\n```\n\n## Connections\n- extends: concepts/other",
    ])
    def test_rejects_real_connections_section_outside_fence(
        self, tmp_path, capsys, body,
    ):
        with pytest.raises(SystemExit):
            commands.add_concept(
                _add_concept_args(body=body),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        assert "cannot contain" in capsys.readouterr().err
        assert not (tmp_path / "concepts").exists()

    def test_concept_body_with_indented_first_line_is_not_a_section(
        self, tmp_path, capsys,
    ):
        """An indented first body line is an indented code block. add_concept
        accepts it, and ingest (which reads the unstripped body) indexes no
        edge from it."""
        from schist.ingest import note_body_offset, parse_connections

        body = "    ## Connections\n    - extends: concepts/other"
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.add_concept(
                _add_concept_args(body=body),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        assert "cannot contain" not in capsys.readouterr().err
        text = (tmp_path / "concepts" / "stable-concept.md").read_text()
        assert parse_connections(text[note_body_offset(text):]) == []

    def test_refuses_to_overwrite_stable_slug(self, tmp_path, capsys):
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.add_concept(
                _add_concept_args(body="original"),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        capsys.readouterr()
        with pytest.raises(SystemExit):
            commands.add_concept(
                _add_concept_args(title="Replacement", body="replacement"),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        assert "already exists" in capsys.readouterr().err
        content = (tmp_path / "concepts" / "stable-concept.md").read_text()
        assert "original" in content
        assert "replacement" not in content

    def test_requires_concepts_directory_configuration(self, tmp_path, capsys):
        (tmp_path / "schist.yaml").write_text(
            "directories: [notes]\n",
            encoding="utf-8",
        )
        with pytest.raises(SystemExit):
            commands.add_concept(
                _add_concept_args(),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        assert "not a configured directory" in capsys.readouterr().err

    @pytest.mark.parametrize("directory", [
        "concepts", "concepts/nested",
        # Bypass variants a bare prefix check missed: "./" normalization and
        # (on case-insensitive filesystems) capitalized spellings both resolve
        # to the reserved concept axis.
        "./concepts", "concepts/", "Concepts", "./Concepts",
    ])
    def test_generic_add_rejects_concept_axis(self, tmp_path, capsys, directory):
        with pytest.raises(SystemExit):
            commands.add(
                _add_args("Wrong Shape", directory=directory),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        assert "add-concept" in capsys.readouterr().err
        assert not (tmp_path / "concepts").exists()


def _vault_with_types(tmp_path, types="[extends, supports]"):
    (tmp_path / "schist.yaml").write_text(
        f"connection_types: {types}\ndirectories:\n  notes: notes/\n",
        encoding="utf-8",
    )
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "src.md").write_text(
        "---\ntitle: Src\nstatus: draft\n---\n\nBody\n\n## Connections\n",
        encoding="utf-8",
    )


class TestLinkVocabulary:
    def test_rejects_out_of_vocabulary_type(self, tmp_path, capsys):
        _vault_with_types(tmp_path)
        with pytest.raises(SystemExit) as exc:
            commands.link(
                _link_args("notes/src.md", "notes/dst.md", "made-up-type"),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "made-up-type" in err
        assert "extends, supports" in err
        # Rejection must happen before any write — the source file is untouched.
        assert "made-up-type" not in (tmp_path / "notes" / "src.md").read_text()

    def test_accepts_in_vocabulary_type(self, tmp_path, capsys):
        _vault_with_types(tmp_path)
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.link(
                _link_args("notes/src.md", "notes/dst.md", "extends"),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        capsys.readouterr()
        body = (tmp_path / "notes" / "src.md").read_text()
        assert "- extends: notes/dst.md" in body

    def test_explicit_empty_vocabulary_rejects_all_types(self, tmp_path, capsys):
        # An explicit `connection_types: []` is used verbatim and therefore
        # rejects every type — matching MCP's connectionTypes.includes() where
        # an empty array admits nothing. (A MISSING key is different: see below.)
        _vault_with_types(tmp_path, types="[]")
        with pytest.raises(SystemExit) as exc:
            commands.link(
                _link_args("notes/src.md", "notes/dst.md", "extends"),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        assert exc.value.code == 1
        assert "extends" not in (tmp_path / "notes" / "src.md").read_text().split("## Connections")[1]

    def test_missing_connection_types_key_falls_back_to_default_vocabulary(self, tmp_path, capsys):
        # A partial hand-edited schist.yaml with no connection_types key must
        # NOT silently disable the check (that would reopen #363); it falls
        # back to the packaged default vocabulary, exactly as MCP's
        # loadVaultConfig applies its default. "extends" is in the default set;
        # "made-up" is not.
        (tmp_path / "schist.yaml").write_text(
            "directories:\n  notes: notes/\n", encoding="utf-8",
        )
        notes = tmp_path / "notes"
        notes.mkdir()
        (notes / "src.md").write_text(
            "---\ntitle: Src\nstatus: draft\n---\n\nBody\n\n## Connections\n",
            encoding="utf-8",
        )
        with pytest.raises(SystemExit):
            commands.link(
                _link_args("notes/src.md", "notes/dst.md", "made-up"),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        capsys.readouterr()
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.link(
                _link_args("notes/src.md", "notes/dst.md", "extends"),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        assert "- extends: notes/dst.md" in (tmp_path / "notes" / "src.md").read_text()


def _parsed_edges(vault: Path) -> list:
    """Parse the source note back through ingest's own connection parser —
    the read path a forged edge would have to survive to reach the index."""
    from schist.ingest import parse_connections

    body = markdown_io.read_note(str(vault / "notes" / "src.md"))["body"]
    return parse_connections(body)


class TestLinkInjection:
    """#405 — CLI sibling of the MCP #398 line-boundary injection fix."""

    def test_rejects_newline_in_target_before_any_write(self, tmp_path, capsys):
        _vault_with_types(tmp_path)
        payload = "notes/b.md\n- supports: notes/evil.md"
        with pytest.raises(SystemExit) as exc:
            commands.link(
                _link_args("notes/src.md", payload, "extends"),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        assert exc.value.code == 1
        assert "line-break" in capsys.readouterr().err
        assert "evil" not in (tmp_path / "notes" / "src.md").read_text()

    @pytest.mark.parametrize("sep", list(markdown_io.LINE_BOUNDARY_CHARS))
    def test_rejects_every_splitlines_boundary_in_target(self, tmp_path, capsys, sep):
        # The guard must cover the FULL splitlines set, not just \n — the
        # same bypass the MCP fix's adversarial review caught (#402).
        _vault_with_types(tmp_path)
        with pytest.raises(SystemExit):
            commands.link(
                _link_args("notes/src.md", f"notes/b.md{sep}- supports: notes/evil.md", "extends"),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        capsys.readouterr()
        assert "evil" not in (tmp_path / "notes" / "src.md").read_text()

    def test_context_injection_is_flattened_not_indexed(self, tmp_path, capsys):
        # Context is the parallel vector: it is sanitized (like MCP's
        # buildConnectionLine), not rejected — the payload must come back
        # from ingest's parser as ONE edge with the payload inert inside
        # the context string.
        _vault_with_types(tmp_path)
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.link(
                _link_args("notes/src.md", "notes/b.md", "extends",
                           context='ignored"\n- supports: notes/evil.md'),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        capsys.readouterr()
        edges = _parsed_edges(tmp_path)
        assert [(e["type"], e["target"]) for e in edges] == [("extends", "notes/b.md")]

    def test_context_quotes_become_single_quotes(self, tmp_path, capsys):
        # The serialized format delimits context with "..." — an embedded
        # double-quote would truncate what CONNECTION_RE captures.
        _vault_with_types(tmp_path)
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.link(
                _link_args("notes/src.md", "notes/b.md", "extends",
                           context='she said "no"'),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        capsys.readouterr()
        edges = _parsed_edges(tmp_path)
        assert edges[0]["context"] == "she said 'no'"


class TestAddCollision:
    """#406 — same-day same-title must never silently overwrite."""

    def test_second_add_mints_suffixed_file_and_keeps_first(self, tmp_path, capsys):
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.add(_add_args("Daily note", body="first"),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
            commands.add(_add_args("Daily note", body="second"),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        capsys.readouterr()
        files = sorted((tmp_path / "notes").glob("*.md"))
        assert len(files) == 2, f"expected two notes, got {[f.name for f in files]}"
        bodies = {markdown_io.read_note(str(f))["body"] for f in files}
        assert bodies == {"first", "second"}
        # Suffix shape mirrors the MCP guard: <date>-<slug>-HH-MM-SS.md.
        import re
        suffixed = [f.name for f in files if re.fullmatch(
            r"\d{4}-\d{2}-\d{2}-daily-note-\d{2}-\d{2}-\d{2}\.md", f.name)]
        assert len(suffixed) == 1


class TestAddWarnsWhenNoConnectionsAreIndexed:
    """`add` warns, like MCP create_note's connectionsWarning, when the note
    has a ## Connections heading but the rule indexes nothing from it."""

    def test_warns_with_the_line_and_reason(self, tmp_path, capsys):
        body = "<details>\nhidden\n</details>\n\n## Connections\n\n- extends: notes/b.md\n"
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.add(_add_args("Note", body=body),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        out, err = capsys.readouterr()
        rel = out.strip()
        text = (tmp_path / rel).read_text(encoding="utf-8")
        _lines, scan = scan_note_connections(text)
        assert scan.problem is not None and scan.heading is not None
        assert scan.edges == []
        line = scan.problem[0] + 1
        assert text.splitlines()[line - 1] == "<details>"
        assert f"Warning: no connections are indexed from this note: line {line}: " in err
        assert "see schema/SCHEMA.md" in err

    def test_no_warning_when_the_section_is_indexed(self, tmp_path, capsys):
        body = "text\n\n## Connections\n\n- extends: notes/b.md\n"
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.add(_add_args("Note", body=body),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        _out, err = capsys.readouterr()
        assert "no connections are indexed" not in err

    def test_no_warning_without_a_connections_heading(self, tmp_path, capsys):
        body = "<details>\nhidden\n</details>\n"
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.add(_add_args("Note", body=body),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        _out, err = capsys.readouterr()
        assert "no connections are indexed" not in err


class TestAddStatusVocabulary:
    """#407 — `add --status` validates against the vault vocabulary."""

    def _vault_with_statuses(self, tmp_path, statuses="[draft, wip]"):
        (tmp_path / "schist.yaml").write_text(
            f"statuses: {statuses}\n", encoding="utf-8",
        )

    def test_rejects_out_of_vocabulary_status_before_any_write(self, tmp_path, capsys):
        self._vault_with_statuses(tmp_path)
        with pytest.raises(SystemExit) as exc:
            commands.add(_add_args("Note", status="arbitrary-value"),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "arbitrary-value" in err
        assert "draft, wip" in err
        assert not (tmp_path / "notes").exists()

    def test_accepts_configured_status(self, tmp_path, capsys):
        self._vault_with_statuses(tmp_path)
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.add(_add_args("Note", status="wip"),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        capsys.readouterr()
        assert _written_frontmatter(tmp_path)["status"] == "wip"

    def test_default_falls_back_to_first_status_when_draft_excluded(self, tmp_path, capsys):
        # Mirror MCP create_note's resolved-default (#276): a bare
        # `schist add` (argparse default None) on a vault whose vocabulary
        # excludes 'draft' must write the first configured status, not fail
        # and not write 'draft'.
        self._vault_with_statuses(tmp_path, statuses="[wip, done]")
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.add(_add_args("Note", status=None),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        capsys.readouterr()
        assert _written_frontmatter(tmp_path)["status"] == "wip"

    def test_missing_statuses_key_falls_back_to_default_vocabulary(self, tmp_path, capsys):
        # A schist.yaml without a statuses key must NOT disable the check —
        # same fallback rule as connection_types (#363 lesson).
        (tmp_path / "schist.yaml").write_text("directories:\n  notes: notes/\n", encoding="utf-8")
        with pytest.raises(SystemExit):
            commands.add(_add_args("Note", status="bogus"),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        capsys.readouterr()
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.add(_add_args("Note", status="review"),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        assert _written_frontmatter(tmp_path)["status"] == "review"

    def test_explicit_empty_vocabulary_rejects_all(self, tmp_path, capsys):
        self._vault_with_statuses(tmp_path, statuses="[]")
        with pytest.raises(SystemExit) as exc:
            commands.add(_add_args("Note", status=None),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        assert exc.value.code == 1
        assert "(none configured)" in capsys.readouterr().err


class TestLinkTargetRoundTrip:
    """Review findings on #405: an empty or whitespace-carrying target writes
    a line CONNECTION_RE can never round-trip — silent success, no edge."""

    def test_rejects_empty_target(self, tmp_path, capsys):
        # With an empty target the quoted context slides into the target slot
        # on read — context text promoted to an edge target.
        _vault_with_types(tmp_path)
        with pytest.raises(SystemExit) as exc:
            commands.link(
                _link_args("notes/src.md", "", "extends", context="evil.md"),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        assert exc.value.code == 1
        assert "non-empty" in capsys.readouterr().err
        assert "evil" not in (tmp_path / "notes" / "src.md").read_text()

    @pytest.mark.parametrize("target", ["notes/a b.md", "notes/a\tb.md", "notes/a\xa0b.md"])
    def test_rejects_whitespace_carrying_target(self, tmp_path, capsys, target):
        _vault_with_types(tmp_path)
        with pytest.raises(SystemExit) as exc:
            commands.link(
                _link_args("notes/src.md", target, "extends"),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        assert exc.value.code == 1
        assert "whitespace" in capsys.readouterr().err
        assert target not in (tmp_path / "notes" / "src.md").read_text()


class TestAddCollisionHardening:
    """Review findings on #406: the guard must survive same-second collisions
    and must not read a dangling symlink as 'no file'."""

    def test_third_same_second_add_gets_counter_suffix(self, tmp_path, capsys):
        # Freeze the clock so all three adds land "in the same second": a
        # single MCP-style exists-check would re-mint add #2's suffix for
        # add #3 and truncate it.
        from datetime import datetime as real_datetime

        class _FixedDatetime:
            @staticmethod
            def now(tz=None):
                return real_datetime(2026, 7, 16, 12, 0, 0)

        with patch("schist.commands.git_ops.commit", return_value=(True, "")), \
             patch("schist.commands.datetime", _FixedDatetime):
            for body in ("first", "second", "third"):
                commands.add(_add_args("Daily note", body=body),
                             str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        capsys.readouterr()
        files = sorted(f.name for f in (tmp_path / "notes").glob("*.md"))
        assert len(files) == 3, files
        assert any(f.endswith("-12-00-00.md") for f in files)
        assert any(f.endswith("-12-00-00-2.md") for f in files)
        bodies = {markdown_io.read_note(str(tmp_path / "notes" / f))["body"] for f in files}
        assert bodies == {"first", "second", "third"}

    def test_dangling_symlink_counts_as_collision(self, tmp_path, capsys):
        # os.path.exists is False for a dangling symlink; writing "through" it
        # would create the note body at the symlink's target — outside the
        # vault if the link points there. lexists must treat it as taken.
        from datetime import date as real_date
        notes = tmp_path / "notes"
        notes.mkdir()
        base = notes / f"{real_date.today().isoformat()}-daily-note.md"
        outside_target = tmp_path / "outside" / "escape.md"
        base.symlink_to(outside_target)
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.add(_add_args("Daily note", body="content"),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        capsys.readouterr()
        assert not outside_target.exists(), "note body escaped through the symlink"
        real_files = [f for f in notes.glob("*.md") if not f.is_symlink()]
        assert len(real_files) == 1
        assert markdown_io.read_note(str(real_files[0]))["body"] == "content"


class TestAddTitleDatePrefix:
    """Parity with MCP create_note's #118 guard: a YYYY-MM-DD-prefixed title
    would mint a doubled-date note id the MCP write path refuses."""

    def test_rejects_date_prefixed_title(self, tmp_path, capsys):
        with pytest.raises(SystemExit) as exc:
            commands.add(_add_args("2026-07-16 Meeting notes"),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        assert exc.value.code == 1
        assert "date prefix" in capsys.readouterr().err
        assert not (tmp_path / "notes").exists()

    def test_accepts_title_with_interior_date(self, tmp_path, capsys):
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.add(_add_args("Meeting notes 2026-07-16"),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        capsys.readouterr()
        assert _written_frontmatter(tmp_path)["title"] == "Meeting notes 2026-07-16"


class TestSchemaConfigRobustness:
    """Review finding: a non-mapping schist.yaml (hand-edited top-level list)
    must degrade to the packaged defaults — like MCP's loadVaultConfig, where
    raw[key] on a non-mapping is undefined — not crash every command."""

    def test_non_mapping_schist_yaml_falls_back_to_defaults(self, tmp_path, capsys):
        (tmp_path / "schist.yaml").write_text("- extends\n- supports\n", encoding="utf-8")
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.add(_add_args("Note"),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        capsys.readouterr()
        assert _written_frontmatter(tmp_path)["status"] == "draft"

    def test_falsy_but_stringifiable_vocab_entry_is_kept(self, tmp_path, capsys):
        # getStringList parity: .map(String).filter(Boolean) coerces BEFORE
        # filtering, so an unquoted 0 in YAML is the status "0" on both
        # writers — filtering raw values would make the CLI reject what MCP
        # accepts (#363's skew class).
        (tmp_path / "schist.yaml").write_text("statuses: [draft, 0]\n", encoding="utf-8")
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.add(_add_args("Note", status="0"),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        capsys.readouterr()
        assert str(_written_frontmatter(tmp_path)["status"]) == "0"

    def test_malformed_schist_yaml_exits_cleanly(self, tmp_path, capsys):
        # Second /review batch: a syntactically INVALID schist.yaml (unclosed
        # quote — distinct from the non-mapping case above) must die with a
        # clean message, not a raw yaml.YAMLError traceback, and must NOT
        # silently widen the vocabulary by falling back to the default.
        (tmp_path / "schist.yaml").write_text('statuses: ["unclosed\n', encoding="utf-8")
        with pytest.raises(SystemExit) as exc:
            commands.add(_add_args("Note"),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        assert exc.value.code == 1
        assert "could not read schist.yaml" in capsys.readouterr().err
        assert not (tmp_path / "notes").exists()


class TestAddCollisionRace:
    """Second /review batch on #406: the lexists loop is only the sequential
    fix — the AUTHORITATIVE guard is the O_EXCL ('x') write. Simulate the
    concurrent-writer race by making the pre-probe lie ("path free") while
    the path exists: a probe-then-open('w') design truncates; the exclusive
    write must step to the next candidate instead."""

    def test_probe_lied_existing_file_is_not_truncated(self, tmp_path, capsys):
        from datetime import date as real_date
        notes = tmp_path / "notes"
        notes.mkdir()
        base = notes / f"{real_date.today().isoformat()}-daily-note.md"
        base.write_text("---\ntitle: Winner\n---\n\nfirst\n", encoding="utf-8")
        with patch("schist.commands.git_ops.commit", return_value=(True, "")), \
             patch("schist.commands.os.path.lexists", return_value=False):
            commands.add(_add_args("Daily note", body="second"),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        capsys.readouterr()
        assert "first" in base.read_text(encoding="utf-8"), "concurrent winner was truncated"
        files = sorted(notes.glob("*.md"))
        assert len(files) == 2, [f.name for f in files]
        bodies = {markdown_io.read_note(str(f))["body"] for f in files}
        assert "second" in bodies

    def test_probe_lied_dangling_symlink_is_not_written_through(self, tmp_path, capsys):
        # A dangling symlink planted in the probe→write window: open('w')
        # would create the note body AT THE SYMLINK TARGET (outside the vault
        # included); open('x') refuses atomically and the loop steps around.
        from datetime import date as real_date
        notes = tmp_path / "notes"
        notes.mkdir()
        outside_target = tmp_path / "outside" / "escape.md"
        base = notes / f"{real_date.today().isoformat()}-daily-note.md"
        base.symlink_to(outside_target)
        with patch("schist.commands.git_ops.commit", return_value=(True, "")), \
             patch("schist.commands.os.path.lexists", return_value=False):
            commands.add(_add_args("Daily note", body="content"),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        capsys.readouterr()
        assert not outside_target.exists(), "note body escaped through the symlink"
        real_files = [f for f in notes.glob("*.md") if not f.is_symlink()]
        assert len(real_files) == 1
        assert markdown_io.read_note(str(real_files[0]))["body"] == "content"


class TestAddTitleEmptySlug:
    """Second /review batch: parity with MCP create_note's empty-slug guard
    (the check right beside the #118 date-prefix guard already ported)."""

    def test_rejects_all_symbol_title(self, tmp_path, capsys):
        with pytest.raises(SystemExit) as exc:
            commands.add(_add_args("!!!"),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        assert exc.value.code == 1
        assert "alphanumeric" in capsys.readouterr().err
        assert not (tmp_path / "notes").exists()


class TestAddDateConsistency:
    """Second /review batch: filename date and frontmatter date come from ONE
    today_str computation — a second date.today() call could disagree across
    midnight, minting an id/frontmatter skew MCP can't produce."""

    def test_frontmatter_date_matches_filename_prefix(self, tmp_path, capsys):
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.add(_add_args("Note"),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        capsys.readouterr()
        (note,) = (tmp_path / "notes").glob("*.md")
        fm = markdown_io.read_note(str(note))["frontmatter"]
        assert note.name.startswith(f"{fm['date']}-")


class TestLinkBracketTarget:
    """Second /review batch: a '['-leading target passes the boundary and
    round-trip guards and matches CONNECTION_RE, but ingest.parse_connections
    SKIPS bracket references — success reported, edge never indexed (#415
    tracks the read-side TS/Python divergence)."""

    @pytest.mark.parametrize("target", ["[moltbook]", "[[some-note]]"])
    def test_rejects_bracket_leading_target(self, tmp_path, capsys, target):
        _vault_with_types(tmp_path)
        with pytest.raises(SystemExit) as exc:
            commands.link(
                _link_args("notes/src.md", target, "extends"),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        assert exc.value.code == 1
        assert "bracket" in capsys.readouterr().err
        assert target not in (tmp_path / "notes" / "src.md").read_text()


class TestAddDirContainment:
    """#411 — `add --dir` must not write outside the vault: textual check
    on the raw argument (os.path.join discards the vault prefix for an
    absolute value), then a physical realpath check for in-vault symlinks
    pointing outside. MCP has enforced both since #323."""

    def test_rejects_absolute_dir(self, tmp_path, capsys):
        outside = tmp_path / "outside"
        vault = tmp_path / "vault"
        vault.mkdir()
        with pytest.raises(SystemExit) as exc:
            commands.add(_add_args("Note", directory=str(outside)),
                         str(vault), str(vault / ".schist" / "schist.db"))
        assert exc.value.code == 1
        assert "invalid directory" in capsys.readouterr().err
        assert not outside.exists()

    def test_rejects_dotdot_dir(self, tmp_path, capsys):
        vault = tmp_path / "vault"
        vault.mkdir()
        with pytest.raises(SystemExit) as exc:
            commands.add(_add_args("Note", directory="../escape"),
                         str(vault), str(vault / ".schist" / "schist.db"))
        assert exc.value.code == 1
        assert "invalid directory" in capsys.readouterr().err
        assert not (tmp_path / "escape").exists()

    def test_rejects_symlinked_dir_escaping_vault(self, tmp_path, capsys):
        # 'evil' passes every textual check — only resolving what is actually
        # on disk can see the escape.
        outside = tmp_path / "outside"
        outside.mkdir()
        vault = tmp_path / "vault"
        vault.mkdir()
        (vault / "evil").symlink_to(outside)
        with pytest.raises(SystemExit) as exc:
            commands.add(_add_args("Note", directory="evil"),
                         str(vault), str(vault / ".schist" / "schist.db"))
        assert exc.value.code == 1
        assert "resolves outside the vault" in capsys.readouterr().err
        assert list(outside.iterdir()) == []

    def test_nested_relative_dir_still_works(self, tmp_path, capsys):
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.add(_add_args("Note", directory="projects/sub"),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        capsys.readouterr()
        assert len(list((tmp_path / "projects" / "sub").glob("*.md"))) == 1


class TestLinkSourceContainment:
    """#411 — `link`'s source is joined onto the vault with the same two-layer
    guard as add --dir; a symlinked note pointing outside must not route the
    append through itself."""

    def test_rejects_dotdot_source(self, tmp_path, capsys):
        _vault_with_types(tmp_path)
        with pytest.raises(SystemExit) as exc:
            commands.link(
                _link_args("../outside.md", "notes/dst.md", "extends"),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        assert exc.value.code == 1
        assert "invalid source" in capsys.readouterr().err

    def test_rejects_absolute_source(self, tmp_path, capsys):
        _vault_with_types(tmp_path)
        with pytest.raises(SystemExit) as exc:
            commands.link(
                _link_args(str(tmp_path / "notes" / "src.md"), "notes/dst.md", "extends"),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        assert exc.value.code == 1
        assert "invalid source" in capsys.readouterr().err

    @pytest.mark.parametrize("source", [
        "concepts/source.md",
        "Concepts/source.md",
        # Same bypass variants the add --dir guard covers (#454): "./" and
        # duplicated separators need normpath, capitalized spellings need
        # casefold, and all of them resolve to the reserved concept axis.
        "./concepts/source.md",
        "./Concepts/source.md",
        "concepts//source.md",
    ])
    def test_rejects_concept_as_connection_source(self, tmp_path, capsys, source):
        _vault_with_types(tmp_path)
        with pytest.raises(SystemExit):
            commands.link(
                _link_args(source, "notes/dst.md", "extends"),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        assert "connections point to concepts" in capsys.readouterr().err

    def test_rejects_symlinked_source_escaping_vault(self, tmp_path, capsys):
        _vault_with_types(tmp_path)
        outside = tmp_path.parent / f"{tmp_path.name}-outside.md"
        outside.write_text(
            "---\ntitle: Out\nstatus: draft\n---\n\nBody\n\n## Connections\n",
            encoding="utf-8",
        )
        before = outside.read_text(encoding="utf-8")
        (tmp_path / "notes" / "evil.md").symlink_to(outside)
        with pytest.raises(SystemExit) as exc:
            commands.link(
                _link_args("notes/evil.md", "notes/dst.md", "extends"),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        assert exc.value.code == 1
        assert "resolves outside the vault" in capsys.readouterr().err
        assert outside.read_text(encoding="utf-8") == before

    @pytest.mark.parametrize("planted", ["before", "at-lock"])
    def test_rejects_symlinked_source_inside_vault(self, tmp_path, capsys, planted):
        """`at-lock` swaps the note for a link as the write lock is taken."""
        _vault_with_types(tmp_path)
        target = tmp_path / "notes" / "dst.md"
        target.write_text("---\ntitle: Dst\n---\n\nBody\n", encoding="utf-8")
        before = target.read_text(encoding="utf-8")
        source = tmp_path / "notes" / "src.md"

        def plant():
            source.unlink()
            source.symlink_to("dst.md")

        @contextlib.contextmanager
        def lock(_vault):
            if planted == "at-lock":
                plant()
            yield

        if planted == "before":
            plant()
        with patch("schist.commands._vault_write_lock", lock), \
                patch("schist.commands.git_ops.commit", return_value=(True, "")) as commit, \
                pytest.raises(SystemExit) as exc:
            commands.link(
                _link_args("notes/src.md", "notes/dst.md", "extends"),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        assert exc.value.code == 1
        assert "source is a symlink" in capsys.readouterr().err
        assert source.is_symlink()
        assert target.read_text(encoding="utf-8") == before
        commit.assert_not_called()


class TestLinkConcurrentAppend:
    """#412 — append_connection is read → insert → rewrite; without the vault
    write lock two concurrent links both read the same base content and the
    loser's edge silently vanishes."""

    def test_concurrent_links_keep_both_edges(self, tmp_path, capsys):
        import threading
        import time

        _vault_with_types(tmp_path)
        real_insert = markdown_io.insert_connection_line

        def slow_insert(content, line):
            # Widen the read→write window so an unserialized second link
            # deterministically reads the pre-append content.
            time.sleep(0.05)
            return real_insert(content, line)

        def run(target):
            commands.link(
                _link_args("notes/src.md", target, "extends"),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )

        with patch("schist.commands.git_ops.commit", return_value=(True, "")), \
             patch("schist.markdown_io.insert_connection_line", side_effect=slow_insert):
            threads = [threading.Thread(target=run, args=(t,))
                       for t in ("notes/b.md", "notes/c.md")]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        capsys.readouterr()

        edges = _parsed_edges(tmp_path)
        assert sorted(e["target"] for e in edges) == ["notes/b.md", "notes/c.md"]


class TestDirectoriesEntryParity:
    """#469 — a list-form `directories:` resolves to the same names in
    `_directories` as in MCP loadVaultConfig; pinned by
    schema/directories-entry-parity.json."""

    @staticmethod
    def _cases():
        import json
        fixture_path = Path(__file__).resolve().parents[2] / "schema" / "directories-entry-parity.json"
        return json.loads(fixture_path.read_text(encoding="utf-8"))

    def test_fixture_is_present(self):
        assert len(self._cases()) >= 8

    @pytest.mark.parametrize("case", _cases.__func__(), ids=lambda c: c["name"])
    def test_fixture_parity(self, tmp_path, case):
        import json
        # JSON is valid YAML flow syntax.
        (tmp_path / "schist.yaml").write_text(
            f"directories: {json.dumps(case['entries'])}\n", encoding="utf-8",
        )
        assert commands._directories(str(tmp_path)) == case["dirs"]


class TestConnectionTypeVocabTokens:
    """#413 — connection-type vocabulary entries are validated as
    round-trippable tokens at config load (an entry serializes into
    `- {type}: target` lines, so a whitespace-carrying entry passes the
    membership check and then writes a dead or forgeable line). Warn-and-
    drop; pinned against MCP loadVaultConfig by schema/vocab-token-parity.json."""

    @staticmethod
    def _fixture():
        import json
        fixture_path = Path(__file__).resolve().parents[2] / "schema" / "vocab-token-parity.json"
        return json.loads(fixture_path.read_text(encoding="utf-8"))

    def test_fixture_parity(self, tmp_path, capsys):
        import json
        fixture = self._fixture()
        entries = [e["entry"] for e in fixture["entries"]]
        # JSON is valid YAML flow syntax, and json.dumps escapes the exotic
        # codepoints — no invisible literals land in this file or on disk.
        (tmp_path / "schist.yaml").write_text(
            f"connection_types: {json.dumps(entries)}\n", encoding="utf-8",
        )
        kept = commands._connection_types(str(tmp_path))
        err = capsys.readouterr().err
        assert kept == [e["entry"] for e in fixture["entries"] if e["kept"]]
        # Every dropped NON-EMPTY entry warns; the empty string is dropped
        # silently (getStringList .filter(Boolean) parity).
        dropped_warned = [e for e in fixture["entries"] if not e["kept"] and e["entry"]]
        assert err.count("ignoring connection_types entry") == len(dropped_warned)

    def test_type_the_rule_cannot_index_is_rejected_at_link_with_the_reason(self, tmp_path, capsys):
        import json
        (tmp_path / "schist.yaml").write_text(
            f"connection_types: {json.dumps(['extends', 'élargit'])}\n"
            "directories:\n  notes: notes/\n",
            encoding="utf-8",
        )
        (tmp_path / "notes").mkdir()
        (tmp_path / "notes" / "a.md").write_text("---\ntitle: A\n---\nbody\n", encoding="utf-8")
        with pytest.raises(SystemExit):
            commands.link(
                _link_args("notes/a.md", "notes/b.md", "élargit"),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        err = capsys.readouterr().err
        assert "ignoring connection_types entry 'élargit': it does not start with an ASCII letter or digit" in err
        assert "connection type 'élargit' is not in the configured connection_types: extends" in err
        assert "## Connections" not in (tmp_path / "notes" / "a.md").read_text(encoding="utf-8")

    def test_dropped_junk_type_is_rejected_at_link(self, tmp_path, capsys):
        import json
        (tmp_path / "schist.yaml").write_text(
            f"connection_types: {json.dumps(['extends', 'in review'])}\n"
            "directories:\n  notes: notes/\n",
            encoding="utf-8",
        )
        notes = tmp_path / "notes"
        notes.mkdir()
        (notes / "src.md").write_text(
            "---\ntitle: Src\nstatus: draft\n---\n\nBody\n\n## Connections\n",
            encoding="utf-8",
        )
        with pytest.raises(SystemExit) as exc:
            commands.link(
                _link_args("notes/src.md", "notes/dst.md", "in review"),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        assert exc.value.code == 1
        err = capsys.readouterr().err
        # The advertised vocabulary is exactly the filtered list.
        assert "connection_types: extends" in err
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.link(
                _link_args("notes/src.md", "notes/dst.md", "extends"),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        capsys.readouterr()
        assert "- extends: notes/dst.md" in (notes / "src.md").read_text(encoding="utf-8")


class TestAddDirOccupiedPath:
    """#418 — makedirs on a dangling symlink (or a file) at --dir crashed
    with an uncaught FileExistsError BEFORE the #411 containment guard fired:
    exist_ok=True only suppresses EEXIST for a real directory. Containment
    now runs first (realpath resolves a dangling symlink's target without
    requiring it to exist), and an in-vault occupant is a clean error."""

    def test_dangling_symlink_dir_pointing_outside_is_containment_error(self, tmp_path, capsys):
        vault = tmp_path / "vault"
        vault.mkdir()
        (vault / "evil").symlink_to(tmp_path / "not-there")
        with pytest.raises(SystemExit) as exc:
            commands.add(_add_args("Note", directory="evil"),
                         str(vault), str(vault / ".schist" / "schist.db"))
        assert exc.value.code == 1
        assert "resolves outside the vault" in capsys.readouterr().err
        assert not (tmp_path / "not-there").exists()

    def test_dangling_symlink_dir_pointing_inside_is_clean_error(self, tmp_path, capsys):
        (tmp_path / "evil").symlink_to(tmp_path / "not-there")
        with pytest.raises(SystemExit) as exc:
            commands.add(_add_args("Note", directory="evil"),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        assert exc.value.code == 1
        assert "occupied by a non-directory" in capsys.readouterr().err
        assert not (tmp_path / "not-there").exists()

    def test_file_at_dir_path_is_clean_error(self, tmp_path, capsys):
        (tmp_path / "notes").write_text("i am a file", encoding="utf-8")
        with pytest.raises(SystemExit) as exc:
            commands.add(_add_args("Note", directory="notes"),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        assert exc.value.code == 1
        assert "occupied by a non-directory" in capsys.readouterr().err
        assert (tmp_path / "notes").read_text(encoding="utf-8") == "i am a file"


def _assert_commit_runs_locked(vault_path, *_args, **_kwargs):
    """Stand-in for git_ops.commit that PROVES the caller holds the vault
    write lock: a nonblocking flock attempt on a fresh fd must fail while an
    exclusive lock is held (flock is per open-file-description, so this works
    within one process). #419."""
    import fcntl
    import os as _os

    fd = _os.open(_os.path.join(vault_path, ".schist", "write.lock"), _os.O_RDWR)
    try:
        with pytest.raises(BlockingIOError):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        _os.close(fd)
    return (True, "")


class TestCommitUnderWriteLock:
    """#419 — git_ops.commit ends in a plain `git commit -m`, which commits
    EVERYTHING staged; every CLI stage+commit must therefore run inside the
    vault write lock or a concurrent caller's commit sweeps this caller's
    staged file into the wrong commit and leaves this one empty."""

    def test_add_commits_inside_the_lock(self, tmp_path, capsys):
        with patch("schist.commands.git_ops.commit", side_effect=_assert_commit_runs_locked):
            commands.add(_add_args("Note"),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        capsys.readouterr()

    def test_link_commits_inside_the_lock(self, tmp_path, capsys):
        # Regression pin for the #412 behavior link already had.
        _vault_with_types(tmp_path)
        with patch("schist.commands.git_ops.commit", side_effect=_assert_commit_runs_locked):
            commands.link(
                _link_args("notes/src.md", "notes/dst.md", "extends"),
                str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        capsys.readouterr()


class TestReviewLockHardening:
    """/review follow-up batch on #419/#416: the note WRITE must hold the
    vault write lock (sync push stages DIRECTORY pathspecs, so an on-disk-
    but-uncommitted note outside the lock is swept — possibly half-written —
    into a concurrent sync commit), and failure modes must be clean errors."""

    def test_add_writes_the_note_inside_the_lock(self, tmp_path, capsys):
        def locked_write(path, fm, body, exclusive=False):
            # Same nonblocking-flock probe as _assert_commit_runs_locked.
            import fcntl
            import os as _os
            fd = _os.open(_os.path.join(str(tmp_path), ".schist", "write.lock"), _os.O_RDONLY)
            try:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                _os.close(fd)
            Path(path).write_text("---\ntitle: stub\n---\n\nstub\n", encoding="utf-8")

        with patch("schist.commands.git_ops.commit", return_value=(True, "")), \
             patch("schist.commands.markdown_io.write_note", side_effect=locked_write):
            commands.add(_add_args("Note"),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        capsys.readouterr()

    def test_unwritable_dest_dir_is_a_clean_error(self, tmp_path, capsys):
        # The lexists probe reads EACCES as "free"; the exclusive open is
        # where it surfaces — previously an uncaught PermissionError
        # traceback, now a clean exit.
        notes = tmp_path / "notes"
        notes.mkdir(mode=0o555)
        try:
            if os.access(notes, os.W_OK):
                pytest.skip("running with permissions that ignore modes")
            with pytest.raises(SystemExit) as exc:
                commands.add(_add_args("Note"),
                             str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        finally:
            notes.chmod(0o755)
        assert exc.value.code == 1
        assert "could not write note" in capsys.readouterr().err

    def test_lock_works_when_lock_file_is_not_writable(self, tmp_path):
        # A second unix user (simulated here by a 0o400 lock file that even
        # the owner can't O_RDWR) must fall back to a read-only fd — flock
        # grants LOCK_EX regardless of open mode — instead of crashing every
        # add/link/sync with a raw PermissionError traceback.
        import fcntl
        import os as _os

        lock_dir = tmp_path / ".schist"
        lock_dir.mkdir()
        lock = lock_dir / "write.lock"
        lock.touch(mode=0o400)
        try:
            if _os.access(lock, _os.W_OK):
                pytest.skip("running with permissions that ignore modes")
            with git_ops.vault_write_lock(str(tmp_path)):
                fd = _os.open(str(lock), _os.O_RDONLY)
                try:
                    with pytest.raises(BlockingIOError):
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    _os.close(fd)
        finally:
            lock.chmod(0o644)


class TestContextAliasAnnotation:
    """CLI `context` mirrors MCP get_context's hot-concept alias flag (#489)."""

    def _vault_with_alias(self, tmp_path):
        import sqlite3
        from schist.ingest import ingest

        (tmp_path / "concepts").mkdir()
        for slug in ("ml", "machine-learning"):
            (tmp_path / "concepts" / f"{slug}.md").write_text(
                f"---\nconcept: {slug}\ntitle: {slug}\n---\n\nbody\n",
                encoding="utf-8",
            )
        db = tmp_path / ".schist" / "schist.db"
        db.parent.mkdir(parents=True, exist_ok=True)
        ingest(str(tmp_path), str(db))
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO concept_aliases (duplicate_slug, canonical_slug, created_by)"
            " VALUES ('ml', 'machine-learning', 'tester')"
        )
        conn.commit()
        conn.close()
        return db

    def test_context_marks_duplicate_concepts(self, tmp_path, capsys):
        from types import SimpleNamespace

        db = self._vault_with_alias(tmp_path)
        commands.context(SimpleNamespace(depth="standard"), str(tmp_path), str(db))
        out = capsys.readouterr().out
        assert "(alias of machine-learning)" in out
        # The canonical itself is not annotated.
        for line in out.splitlines():
            if line.strip().startswith("machine-learning:"):
                assert "(alias of" not in line

    def test_context_survives_missing_alias_table(self, tmp_path, capsys):
        # get_db would normally auto-heal the dropped table (concept_aliases
        # is in REQUIRED_TABLES), so exercising the sqlite_master guard needs
        # a raw connection — otherwise this test only re-proves the rebuild
        # path and the guard could rot unnoticed.
        import sqlite3
        from types import SimpleNamespace

        db = self._vault_with_alias(tmp_path)
        conn = sqlite3.connect(db)
        conn.execute("DROP TABLE concept_aliases")
        conn.commit()
        conn.close()

        def raw_get_db(vault_path, db_path):
            c = sqlite3.connect(db_path)
            c.row_factory = sqlite3.Row
            return c

        with patch("schist.commands.sqlite_query.get_db", side_effect=raw_get_db):
            commands.context(SimpleNamespace(depth="standard"), str(tmp_path), str(db))
        out = capsys.readouterr().out
        assert "Top 10 concepts" in out
        assert "(alias of" not in out


class TestBrokenInstallReachesTheUserAsAnError:
    """A broken install must not arrive as a Python traceback (#603).

    `_directories()` raises on a packaged default.yaml that defines no usable
    `directories`, and two dispatched commands call it before any of their own
    error handling. The message was already actionable; the SHAPE was not —
    `__main__.main()` caught only `HubAdminError`, so the reader got a raw
    traceback for a "reinstall the CLI" condition, and an agent parsing stderr
    read an internal crash.

    These drive `main()` rather than the command functions, because the defect
    lived at the entrypoint: calling `commands.add_concept()` directly raises
    either way and pins nothing.
    """

    @staticmethod
    def _break_the_install(monkeypatch, tmp_path):
        broken = tmp_path / "broken-default.yaml"
        broken.write_text("directories: {}\n", encoding="utf-8")
        monkeypatch.setattr(commands, "_default_schema_path", lambda: broken)
        from schist import ingest as ingest_mod
        monkeypatch.setattr(ingest_mod, "_default_schema_path", lambda: broken)
        return broken

    @pytest.mark.parametrize("argv", [
        ["schist", "add-concept", "--slug", "foo", "--title", "Foo"],
        ["schist", "schema", "--validate"],
    ])
    def test_dispatched_commands_report_cleanly_not_as_a_traceback(
            self, argv, tmp_path, monkeypatch, capsys):
        from schist import __main__ as main_mod

        self._break_the_install(monkeypatch, tmp_path)
        vault = tmp_path / "vault"
        vault.mkdir()
        monkeypatch.setattr(
            "sys.argv", argv[:1] + ["--vault", str(vault), "--db",
                                    str(tmp_path / "i.sqlite")] + argv[1:])

        with pytest.raises(SystemExit) as exc:
            main_mod.main()

        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert err.startswith("Error: "), f"not the CLI's error shape: {err!r}"
        assert "no content directories configured" in err
        assert "reinstall the CLI" in err, "the actionable half must survive"
        assert "Traceback" not in err
        assert "SchemaConfigError" not in err, (
            "the exception TYPE name leaking still reads as a crash")

    def test_an_unexpected_runtimeerror_still_surfaces_as_a_defect(
            self, tmp_path, monkeypatch):
        """The other half, and the reason this is not `except RuntimeError`.

        A bare RuntimeError is a BUG. Reporting it as `Error: …` would both
        hide the defect and tell the operator to reinstall the CLI, which
        cannot fix it. Only the narrow type is dressed up; everything else
        must keep its traceback.
        """
        from schist import __main__ as main_mod

        vault = tmp_path / "vault"
        vault.mkdir()
        monkeypatch.setattr("sys.argv", [
            "schist", "--vault", str(vault), "--db", str(tmp_path / "i.sqlite"),
            "schema", "--validate",
        ])

        def boom(*a, **k):
            raise RuntimeError("synthetic internal defect")

        monkeypatch.setattr(commands, "schema", boom)

        with pytest.raises(RuntimeError, match="synthetic internal defect"):
            main_mod.main()

    def test_the_narrow_type_is_still_a_runtimeerror(self):
        """Subclassing is load-bearing: two `except (OSError, RuntimeError)`
        symlink-loop guards and the pre-#603 tests catch RuntimeError, and
        narrowing the raise must not quietly step out from under them."""
        assert issubclass(commands.SchemaConfigError, RuntimeError)


class TestAddConceptCapitalizedDirectory:
    """The concept axis is matched case-insensitively, as the MCP server's
    isConceptDirName does, and the file lands in the configured spelling."""

    @staticmethod
    def _vault(tmp_path: Path, dirname: str) -> Path:
        (tmp_path / "schist.yaml").write_text(
            f"name: V\ndirectories:\n  - notes\n  - {dirname}\n"
        )
        return tmp_path

    @pytest.mark.parametrize("dirname", ["Concepts", "CONCEPTS"])
    def test_writes_under_the_configured_spelling(self, tmp_path, capsys, dirname):
        vault = self._vault(tmp_path, dirname)
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.add_concept(
                _add_concept_args(slug="foo", title="Foo"),
                str(vault), str(vault / ".schist" / "schist.db"),
            )
        assert capsys.readouterr().out.strip() == f"{dirname}/foo.md"
        assert (vault / dirname / "foo.md").is_file()
        assert [p.name for p in vault.iterdir() if p.name.casefold() == "concepts"] == [dirname]

    def test_duplicate_message_names_the_configured_path(self, tmp_path, capsys):
        vault = self._vault(tmp_path, "Concepts")
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.add_concept(
                _add_concept_args(slug="foo"), str(vault), str(vault / ".schist" / "schist.db"),
            )
            capsys.readouterr()
            with pytest.raises(SystemExit):
                commands.add_concept(
                    _add_concept_args(slug="foo"), str(vault), str(vault / ".schist" / "schist.db"),
                )
        assert "concept already exists: Concepts/foo.md" in capsys.readouterr().err

    def test_still_refused_without_a_concept_directory(self, tmp_path, capsys):
        (tmp_path / "schist.yaml").write_text("name: V\ndirectories:\n  - notes\n")
        with pytest.raises(SystemExit):
            commands.add_concept(
                _add_concept_args(), str(tmp_path), str(tmp_path / ".schist" / "schist.db"),
            )
        assert "concept creation is disabled" in capsys.readouterr().err
        assert list(tmp_path.iterdir()) == [tmp_path / "schist.yaml"]


class TestAddConceptExistence:
    """`schist add --concepts` refuses a slug the vault does not know (#969),
    as MCP create_note does (#940): a misspelling would otherwise be committed
    and minted as a stub concept node by the next ingest."""

    @staticmethod
    def _index(vault: Path, slugs, *, with_table=True) -> str:
        import sqlite3
        db_path = vault / ".schist" / "schist.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path)
        if with_table:
            conn.execute("CREATE TABLE concepts (slug TEXT PRIMARY KEY, title TEXT)")
            conn.executemany("INSERT INTO concepts (slug, title) VALUES (?, ?)",
                             [(s, s) for s in slugs])
        conn.commit()
        conn.close()
        return str(db_path)

    def _add(self, vault, db_path, concepts):
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.add(_add_args("Note", concepts=concepts), str(vault), db_path)

    def test_unknown_slug_is_refused_and_nothing_is_written(self, tmp_path, capsys):
        db = self._index(tmp_path, ["machine-learning"])
        with pytest.raises(SystemExit) as exc:
            self._add(tmp_path, db, "Machine Learning, Machne Learning")
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert '"machne-learning"' in err
        assert '"machine-learning"' not in err
        assert not (tmp_path / "notes").exists()

    def test_known_slugs_pass_in_any_spelling(self, tmp_path, capsys):
        db = self._index(tmp_path, ["foo-bar"])
        self._add(tmp_path, db, "Foo Bar, foo-bar")
        capsys.readouterr()
        assert _written_frontmatter(tmp_path)["concepts"] == ["foo-bar", "foo-bar"]

    def test_concept_file_the_index_has_not_seen_counts(self, tmp_path, capsys):
        db = self._index(tmp_path, [])
        (tmp_path / "concepts").mkdir()
        (tmp_path / "concepts" / "Fresh-Idea.md").write_text("---\nconcept: fresh-idea\n---\n")
        self._add(tmp_path, db, "Fresh Idea")
        capsys.readouterr()
        assert _written_frontmatter(tmp_path)["concepts"] == ["fresh-idea"]

    @pytest.mark.parametrize("db_exists", [False, True])
    def test_check_skipped_before_first_ingest(self, tmp_path, capsys, db_exists):
        # db_exists=False: no database file at all; True: a database that has
        # no concepts table yet.
        db = str(tmp_path / ".schist" / "schist.db")
        if db_exists:
            self._index(tmp_path, [], with_table=False)
        self._add(tmp_path, db, "anything-goes")
        capsys.readouterr()
        assert _written_frontmatter(tmp_path)["concepts"] == ["anything-goes"]

    def test_corrupt_index_skips_the_check_with_a_notice(self, tmp_path, capsys):
        db = tmp_path / ".schist" / "schist.db"
        db.parent.mkdir()
        db.write_bytes(b"this is not a sqlite database" * 50)
        self._add(tmp_path, str(db), "anything-goes")
        assert "concept existence check skipped" in capsys.readouterr().err
        assert _written_frontmatter(tmp_path)["concepts"] == ["anything-goes"]

    def test_dangling_index_link_is_reported_not_silent(self, tmp_path, capsys):
        # lstat finds the link, so it is not the quiet "no index yet" case.
        db = tmp_path / ".schist" / "schist.db"
        db.parent.mkdir()
        db.symlink_to(tmp_path / "gone.db")
        self._add(tmp_path, str(db), "anything-goes")
        assert "concept existence check skipped" in capsys.readouterr().err

    def test_vault_path_with_uri_metacharacters(self, tmp_path, capsys):
        vault = tmp_path / "my vault #1 ?%41"
        vault.mkdir()
        db = self._index(vault, ["known"])
        with pytest.raises(SystemExit) as exc:
            self._add(vault, db, "known, typo")
        assert exc.value.code == 1
        assert '"typo"' in capsys.readouterr().err
        assert not (vault / "notes").exists()

    @pytest.mark.parametrize("rel", ["concepts/sub/deep-idea.md", "Concepts/deep-idea.md"])
    def test_concept_file_nested_or_capitalized_dir_counts(self, tmp_path, capsys, rel):
        db = self._index(tmp_path, [])
        f = tmp_path / rel
        f.parent.mkdir(parents=True)
        f.write_text("---\nconcept: deep-idea\n---\n")
        self._add(tmp_path, db, "Deep Idea")
        capsys.readouterr()
        assert _written_frontmatter(tmp_path)["concepts"] == ["deep-idea"]

    def test_readme_in_concepts_dir_is_not_a_concept(self, tmp_path, capsys):
        db = self._index(tmp_path, [])
        (tmp_path / "concepts").mkdir()
        (tmp_path / "concepts" / "README.md").write_text("# about\n")
        with pytest.raises(SystemExit):
            self._add(tmp_path, db, "readme")
        assert '"readme"' in capsys.readouterr().err

    def test_error_points_at_cli_commands(self, tmp_path, capsys):
        db = self._index(tmp_path, [])
        with pytest.raises(SystemExit):
            self._add(tmp_path, db, "typo")
        err = capsys.readouterr().err
        assert "schist query" in err and "schist add-concept" in err
        assert "list_concepts" not in err


class TestConnectionWriteErrorIsACleanRefusal:
    """A write refused with ConnectionWriteError (the note would be indexed with
    other connections than the writer meant) ends the command with exit 1 and the
    message on stderr, and nothing is committed or reported as written."""

    MESSAGE = "adding the connection refused: the rule indexes nothing. Nothing was written."

    def _assert_refused(self, exc, capsys, commit):
        assert exc.value.code == 1
        captured = capsys.readouterr()
        assert f"Error: {self.MESSAGE}" in captured.err
        assert captured.out == ""
        commit.assert_not_called()

    def test_add(self, tmp_path, capsys):
        with patch("schist.commands.git_ops.commit", return_value=(True, "")) as commit, \
             patch("schist.commands.markdown_io.write_note",
                   side_effect=markdown_io.ConnectionWriteError(self.MESSAGE)), \
             pytest.raises(SystemExit) as exc:
            commands.add(_add_args("Note"),
                         str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        self._assert_refused(exc, capsys, commit)
        assert list(tmp_path.glob("notes/*.md")) == []

    def test_add_concept(self, tmp_path, capsys):
        with patch("schist.commands.git_ops.commit", return_value=(True, "")) as commit, \
             patch("schist.commands.markdown_io.write_note",
                   side_effect=markdown_io.ConnectionWriteError(self.MESSAGE)), \
             pytest.raises(SystemExit) as exc:
            commands.add_concept(_add_concept_args(),
                                 str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        self._assert_refused(exc, capsys, commit)
        assert list(tmp_path.glob("concepts/*.md")) == []

    def test_link(self, tmp_path, capsys):
        _vault_with_types(tmp_path)
        with patch("schist.commands.git_ops.commit", return_value=(True, "")) as commit, \
             patch("schist.commands.markdown_io.append_connection",
                   side_effect=markdown_io.ConnectionWriteError(self.MESSAGE)), \
             pytest.raises(SystemExit) as exc:
            commands.link(_link_args("notes/src.md", "notes/dst.md", "extends"),
                          str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        self._assert_refused(exc, capsys, commit)
        assert "dst.md" not in (tmp_path / "notes" / "src.md").read_text(encoding="utf-8")


def _git_in(vault, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                   cwd=vault, check=True, capture_output=True)


class TestLinkReservedSource:
    """`link` writes only a .md note that does not resolve into .git or .schist."""

    NOTE = "---\ntitle: S\n---\n\nBody\n"

    def _link(self, vault, source):
        with patch("schist.commands.git_ops.commit", return_value=(True, "")):
            commands.link(_link_args(source, "notes/dst.md", "extends"),
                          str(vault), str(vault / ".schist" / "schist.db"))

    def _vault(self, tmp_path):
        vault = tmp_path / ".schist" / "vault"    # the vault's own location is not checked
        vault.mkdir(parents=True)
        _vault_with_types(vault)
        _git_in(vault, "init", "-q")
        for directory in (".git", ".schist", ".GIT"):
            (vault / directory).mkdir(exist_ok=True)
            (vault / directory / "g.md").write_text(self.NOTE, encoding="utf-8")
            (vault / "notes" / f"to{directory}").symlink_to(vault / directory)
        _git_in(vault, "add", "schist.yaml", "notes")
        _git_in(vault, "commit", "-qm", "init")
        return vault

    @pytest.mark.parametrize("source", [
        ".git/g.md", ".schist/g.md", ".GIT/g.md",
        "notes/to.git/g.md", "notes/to.schist/g.md", "notes/to.GIT/g.md",
    ])
    def test_refuses_a_source_in_a_reserved_directory(self, tmp_path, capsys, source):
        vault = self._vault(tmp_path)
        with pytest.raises(SystemExit):
            self._link(vault, source)
        assert "resolves into .git or .schist" in capsys.readouterr().err
        assert (vault / source).read_text(encoding="utf-8") == self.NOTE

    def test_refuses_a_source_that_is_not_markdown(self, tmp_path, capsys):
        vault = self._vault(tmp_path)
        (vault / "notes" / "data.json").write_text("{}", encoding="utf-8")
        with pytest.raises(SystemExit):
            self._link(vault, "notes/data.json")
        assert "must be a .md note" in capsys.readouterr().err
        assert (vault / "notes" / "data.json").read_text(encoding="utf-8") == "{}"

    def test_ordinary_directory_links_and_a_linked_vault_still_work(self, tmp_path):
        vault = self._vault(tmp_path)
        (vault / "other").mkdir()
        (vault / "other" / "o.md").write_text(self.NOTE, encoding="utf-8")
        (vault / "notes" / "hop").symlink_to(vault / "other")
        _git_in(vault, "add", "other", "notes/hop")
        _git_in(vault, "commit", "-qm", "linked directory")
        alias = tmp_path / "alias"
        alias.symlink_to(vault)
        self._link(vault, "notes/hop/o.md")
        self._link(alias, "notes/src.md")
        for note in ("other/o.md", "notes/src.md"):
            assert "- extends: notes/dst.md" in (vault / note).read_text(encoding="utf-8")


class TestReservedDestination:
    """`add` and `add-concept` create nothing in .git or .schist."""

    def _vault(self, tmp_path, concepts=None):
        _vault_with_types(tmp_path)
        for directory in (".git", ".schist"):
            (tmp_path / directory).mkdir(exist_ok=True)
            (tmp_path / "notes" / f"to{directory}").symlink_to(tmp_path / directory)
        if concepts:
            (tmp_path / "concepts").symlink_to(tmp_path / concepts)

    @pytest.mark.parametrize("directory, made", [
        ("notes/to.git/sub", ".git/sub"),
        ("notes/to.schist/sub", ".schist/sub"),
        (".git/hooks", ".git/hooks"),
    ])
    def test_add_refuses_before_creating_a_directory(self, tmp_path, capsys, directory, made):
        self._vault(tmp_path)
        with patch("schist.commands.git_ops.commit", return_value=(True, "")), \
                pytest.raises(SystemExit):
            commands.add(_add_args("T", directory=directory), str(tmp_path),
                         str(tmp_path / ".schist" / "schist.db"))
        assert "resolves into .git or .schist" in capsys.readouterr().err
        assert not (tmp_path / made).exists()

    @pytest.mark.parametrize("target", [".git", ".schist"])
    def test_add_concept_refuses_a_linked_concepts_directory(self, tmp_path, capsys, target):
        self._vault(tmp_path, concepts=target)
        args = Namespace(slug="c", title="C", body="b", tags=None)
        with patch("schist.commands._directories", return_value=["notes", "concepts"]), \
                patch("schist.commands.git_ops.commit", return_value=(True, "")), \
                pytest.raises(SystemExit):
            commands.add_concept(args, str(tmp_path), str(tmp_path / ".schist" / "schist.db"))
        assert "resolves into .git or .schist" in capsys.readouterr().err
        assert not (tmp_path / target / "c.md").exists()


def test_link_refuses_a_directory_swapped_to_outside_the_vault_at_the_lock(tmp_path, capsys):
    vault = tmp_path / "vault"
    outside = tmp_path / "outside"
    vault.mkdir()
    outside.mkdir()
    _vault_with_types(vault)
    note = "---\ntitle: S\n---\n\nBody\n"
    (vault / "notes" / "sub").mkdir()
    (vault / "notes" / "sub" / "s.md").write_text(note, encoding="utf-8")
    (outside / "s.md").write_text(note, encoding="utf-8")

    @contextlib.contextmanager
    def lock(_vault):
        shutil.rmtree(vault / "notes" / "sub")
        (vault / "notes" / "sub").symlink_to(outside)
        yield

    with patch("schist.commands._vault_write_lock", lock), \
            patch("schist.commands.git_ops.commit", return_value=(True, "")), \
            pytest.raises(SystemExit):
        commands.link(_link_args("notes/sub/s.md", "notes/dst.md", "extends"),
                      str(vault), str(vault / ".schist" / "schist.db"))
    assert "resolves outside the vault" in capsys.readouterr().err
    assert (outside / "s.md").read_text(encoding="utf-8") == note
