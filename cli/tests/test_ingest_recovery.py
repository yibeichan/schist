# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""A corrupt index is replaced by the next rebuild; a healthy one never is (#1032)."""

import errno
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

import pytest

from schist import ingest as ingest_mod

NOTES = 40


@pytest.fixture
def indexed(tmp_path: Path):
    """A vault with a built index holding one concept alias."""
    vault = tmp_path / "vault"
    (vault / "notes").mkdir(parents=True)
    (vault / "concepts").mkdir()
    (vault / ".schist").mkdir()
    for slug in ("backprop", "backpropagation"):
        (vault / "concepts" / f"{slug}.md").write_text(
            f"---\nconcept: {slug}\ntitle: {slug}\n---\n\nBody.\n"
        )
    for i in range(NOTES):
        (vault / "notes" / f"n{i}.md").write_text(
            f"---\ntitle: note {i}\n---\n\n" + f"word{i} alpha beta " * 100 + "\n"
        )
    db = vault / ".schist" / "schist.db"
    ingest_mod.ingest(str(vault), str(db))
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO concept_aliases (duplicate_slug, canonical_slug, created_by) "
        "VALUES ('backprop', 'backpropagation', 'tester')"
    )
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    return vault, db


def _schist_ingest(monkeypatch, vault: Path, db: Path) -> None:
    """The console script the post-commit hook and the MCP server run."""
    monkeypatch.setattr(sys, "argv", ["schist-ingest", "--vault", str(vault), "--db", str(db)])
    ingest_mod.main()


def _zap_page(db: Path, name: str) -> None:
    conn = sqlite3.connect(db)
    page, size = conn.execute(
        "SELECT rootpage, (SELECT page_size FROM pragma_page_size) "
        "FROM sqlite_master WHERE name = ?",
        (name,),
    ).fetchone()
    conn.close()
    with open(db, "r+b") as f:
        f.seek((page - 1) * size)
        f.write(b"\xa5" * size)


def _rows(db: Path, sql: str) -> list:
    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _copies(db: Path) -> list[Path]:
    return sorted(p for p in db.parent.iterdir() if ".db.bak." in p.name)


def _leftovers(db: Path) -> list[str]:
    return [p.name for p in db.parent.iterdir() if ".rebuild" in p.name]


DAMAGE = {
    # name: (how to damage the file, whether the aliases can still be read)
    "not a database": (lambda db: db.write_bytes(b"not a database\n" * 500), False),
    "truncated": (lambda db: db.write_bytes(db.read_bytes()[: db.stat().st_size // 2]), False),
    "header": (lambda db: db.write_bytes(b"\0" * 100 + db.read_bytes()[100:]), False),
    "table page": (lambda db: _zap_page(db, "docs"), True),
    "index page": (lambda db: _zap_page(db, "idx_docs_date"), True),
    "full-text config": (lambda db: _zap_page(db, "docs_fts_config"), True),
    "alias index": (lambda db: _zap_page(db, "sqlite_autoindex_concept_aliases_1"), True),
}


@pytest.mark.parametrize("kind", DAMAGE)
def test_schist_ingest_replaces_a_corrupt_index(indexed, monkeypatch, capsys, kind):
    vault, db = indexed
    damage, aliases_readable = DAMAGE[kind]
    damage(db)
    damaged = db.read_bytes()

    _schist_ingest(monkeypatch, vault, db)

    assert _rows(db, "PRAGMA quick_check") == [("ok",)]
    assert _rows(db, "SELECT count(*) FROM docs") == [(NOTES + 2,)]
    expected = [("backprop",)] if aliases_readable else []
    assert _rows(db, "SELECT duplicate_slug FROM concept_aliases") == expected
    [kept] = _copies(db)
    assert kept.read_bytes() == damaged
    assert _leftovers(db) == []
    err = capsys.readouterr().err
    assert str(kept) in err
    assert ("aliases could not be read" in err) is not aliases_readable
    assert f"rebuilt with {len(expected)} concept aliases" in err


@pytest.mark.parametrize("code", [
    sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_FULL,
    sqlite3.SQLITE_IOERR, sqlite3.SQLITE_IOERR | (1 << 8), sqlite3.SQLITE_READONLY,
    sqlite3.SQLITE_PERM, sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_PROTOCOL, None,
])
def test_other_failures_leave_even_a_damaged_file_in_place(indexed, monkeypatch, code):
    """The result code of the failure decides, not its class or a later look."""
    vault, db = indexed
    _zap_page(db, "docs")
    before = db.read_bytes()

    def fail(*args):
        error = sqlite3.OperationalError("failed")
        if code is not None:
            error.sqlite_errorcode = code
        raise error

    monkeypatch.setattr(ingest_mod, "_ingest_file", fail)
    with pytest.raises(sqlite3.OperationalError):
        ingest_mod.ingest(str(vault), str(db))

    assert db.read_bytes() == before
    assert _copies(db) == []


def test_a_locked_healthy_index_is_not_replaced(indexed):
    vault, db = indexed
    holder = sqlite3.connect(db)
    holder.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            ingest_mod.ingest(str(vault), str(db))
    finally:
        holder.close()
    assert _copies(db) == []


def test_a_corruption_error_alone_does_not_replace_a_sound_file(indexed, monkeypatch):
    vault, db = indexed
    real = ingest_mod._ingest_file

    def fail_on_the_live_file(vault_path, path):
        if ".rebuild" in path:
            return real(vault_path, path)
        error = sqlite3.DatabaseError("database disk image is malformed")
        error.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
        raise error

    monkeypatch.setattr(ingest_mod, "_ingest_file", fail_on_the_live_file)
    with pytest.raises(sqlite3.DatabaseError):
        ingest_mod.ingest(str(vault), str(db))
    assert _copies(db) == []


@pytest.mark.parametrize("stop", ["disk full", "killed"])
def test_an_unfinished_recovery_loses_nothing(indexed, monkeypatch, capsys, stop):
    vault, db = indexed
    _zap_page(db, "docs")
    before = db.read_bytes()
    real = ingest_mod._ingest_file

    def fail_on_the_new_file(vault_path, path):
        if not ".rebuild" in path:
            return real(vault_path, path)
        Path(path).write_bytes(b"half")
        if stop == "killed":
            raise KeyboardInterrupt
        error = sqlite3.OperationalError("database or disk is full")
        error.sqlite_errorcode = sqlite3.SQLITE_FULL
        raise error

    with monkeypatch.context() as patch:
        patch.setattr(ingest_mod, "_ingest_file", fail_on_the_new_file)
        with pytest.raises(KeyboardInterrupt if stop == "killed" else SystemExit):
            _schist_ingest(patch, vault, db)

    assert db.read_bytes() == before
    assert _copies(db) == []
    assert _leftovers(db) == []
    if stop == "disk full":
        assert "previous index kept" not in capsys.readouterr().err

    ingest_mod.ingest(str(vault), str(db))
    assert _rows(db, "SELECT duplicate_slug FROM concept_aliases") == [("backprop",)]


def test_a_symlinked_index_is_replaced_where_it_points(indexed, tmp_path):
    vault, db = indexed
    target = tmp_path / "elsewhere" / "index.db"
    target.parent.mkdir()
    shutil.move(db, target)
    db.symlink_to(target)
    _zap_page(target, "docs")

    ingest_mod.ingest(str(vault), str(db))

    assert db.is_symlink()
    assert _rows(db, "SELECT duplicate_slug FROM concept_aliases") == [("backprop",)]
    assert [p.name for p in target.parent.iterdir() if ".bak." in p.name]


def test_an_alias_index_that_disagrees_with_its_table_is_replaced(indexed):
    """integrity_check reports this as rows, not as an error."""
    vault, db = indexed
    conn = sqlite3.connect(db)
    page, size = conn.execute(
        "SELECT rootpage, (SELECT page_size FROM pragma_page_size) FROM sqlite_master "
        "WHERE name = 'sqlite_autoindex_concept_aliases_1'"
    ).fetchone()
    start = (page - 1) * size
    older = db.read_bytes()[start : start + size]
    conn.execute(
        "INSERT INTO concept_aliases (duplicate_slug, canonical_slug, created_by) "
        "VALUES ('backpropagation', 'backprop', 'tester')"
    )
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    with open(db, "r+b") as f:
        f.seek(start)
        f.write(older)

    ingest_mod.ingest(str(vault), str(db))

    assert _rows(db, "PRAGMA integrity_check") == [("ok",)]
    assert len(_rows(db, "SELECT * FROM concept_aliases")) == 2
    assert _copies(db)


def _add_alias(db: Path, duplicate: str, canonical: str) -> None:
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO concept_aliases (duplicate_slug, canonical_slug, created_by) "
        "VALUES (?, ?, 'tester')",
        (duplicate, canonical),
    )
    conn.commit()
    conn.close()


def _aliases(db: Path) -> list[str]:
    return [r[0] for r in _rows(db, "SELECT duplicate_slug FROM concept_aliases ORDER BY 1")]


def test_a_stale_alias_index_page_is_replaced(indexed):
    """The index has as many entries as the table has rows, so quick_check
    passes; only integrity_check compares the two."""
    vault, db = indexed
    conn = sqlite3.connect(db)
    page, size = conn.execute(
        "SELECT rootpage, (SELECT page_size FROM pragma_page_size) FROM sqlite_master "
        "WHERE name = 'sqlite_autoindex_concept_aliases_1'"
    ).fetchone()
    start = (page - 1) * size
    older = db.read_bytes()[start : start + size]
    conn.execute("UPDATE concept_aliases SET created_by = 'x', duplicate_slug = 'backpropagation', "
                 "canonical_slug = 'backprop'")
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    with open(db, "r+b") as f:
        f.seek(start)
        f.write(older)
    assert _rows(db, "PRAGMA quick_check") == [("ok",)]

    ingest_mod.ingest(str(vault), str(db))

    assert _rows(db, "PRAGMA integrity_check") == [("ok",)]
    assert _aliases(db) == ["backpropagation"]
    assert _copies(db)


@pytest.mark.parametrize("stop", [OSError(errno.ESTALE, "stale file handle"), KeyboardInterrupt()],
                         ids=["error", "killed"])
@pytest.mark.parametrize("step", ["_fold_wal", "_keep_copy", "replace"])
def test_the_index_path_is_never_empty(indexed, monkeypatch, step, stop):
    vault, db = indexed
    _zap_page(db, "docs")
    before = db.read_bytes()

    def fail(*args):
        raise stop

    with monkeypatch.context() as patch:
        patch.setattr(ingest_mod.os if step == "replace" else ingest_mod, step, fail)
        with pytest.raises(
            KeyboardInterrupt if isinstance(stop, KeyboardInterrupt) else ingest_mod.IndexRecoveryError
        ):
            ingest_mod.ingest(str(vault), str(db))

    assert db.read_bytes() == before
    assert _leftovers(db) == []
    ingest_mod.ingest(str(vault), str(db))
    assert _aliases(db) == ["backprop"]


def test_a_file_system_without_hard_links_gets_a_copy(indexed, monkeypatch):
    vault, db = indexed
    _zap_page(db, "docs")
    before = db.read_bytes()

    def no_links(*args):
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(ingest_mod.os, "link", no_links)
    ingest_mod.ingest(str(vault), str(db))

    [kept] = _copies(db)
    assert kept.read_bytes() == before
    assert _aliases(db) == ["backprop"]


def test_the_new_index_keeps_the_mode_of_the_old_one(indexed):
    vault, db = indexed
    os.chmod(db, 0o660)
    _zap_page(db, "docs")
    ingest_mod.ingest(str(vault), str(db))
    assert db.stat().st_mode & 0o777 == 0o660


def _alias_only_in_wal(db: Path) -> None:
    """Leave the files as a killed writer would: one alias only in the -wal."""
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=wal")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute(
        "INSERT INTO concept_aliases (duplicate_slug, canonical_slug, created_by) "
        "VALUES ('backpropagation', 'backprop', 'tester')"
    )
    conn.commit()
    main, wal = db.read_bytes(), Path(f"{db}-wal").read_bytes()
    conn.close()
    db.write_bytes(main)
    Path(f"{db}-wal").write_bytes(wal)
    Path(f"{db}-shm").unlink(missing_ok=True)


def test_what_the_wal_holds_stays_with_the_old_file(indexed, monkeypatch):
    """A kill just before the swap: the old index, on its own, still has every
    alias, and no -wal is left to be applied to the new one."""
    vault, db = indexed
    _alias_only_in_wal(db)
    _zap_page(db, "docs")

    def kill(*args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(ingest_mod.os, "replace", kill)
        with pytest.raises(KeyboardInterrupt):
            ingest_mod.ingest(str(vault), str(db))
    assert not Path(f"{db}-wal").exists()
    assert _aliases(db) == ["backprop", "backpropagation"]

    ingest_mod.ingest(str(vault), str(db))
    assert _aliases(db) == ["backprop", "backpropagation"]


def test_an_index_whose_wal_is_in_use_is_left_for_later(indexed):
    vault, db = indexed
    _zap_page(db, "docs")
    reader = sqlite3.connect(db, isolation_level=None)
    reader.execute("PRAGMA journal_mode=wal")
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM concepts").fetchone()
    _add_alias(db, "backpropagation", "backprop")

    try:
        with pytest.raises(ingest_mod.IndexRecoveryError, match="database is locked"):
            ingest_mod.ingest(str(vault), str(db))
        assert _copies(db) == []
    finally:
        reader.close()
    ingest_mod.ingest(str(vault), str(db))
    assert _aliases(db) == ["backprop", "backpropagation"]


def test_a_second_recovery_does_not_disturb_the_first(indexed, monkeypatch):
    """The lock can be unavailable. A whole recovery runs while another one has
    built its new index and not yet swapped it in."""
    vault, db = indexed
    _zap_page(db, "docs")
    real = ingest_mod._recover_aliases
    built = []

    def run_another_first(old, new):
        built.append(new)
        if len(built) == 1:
            ingest_mod.ingest(str(vault), str(db), serialize=False)
            assert os.path.exists(new), "the other recovery removed this one's file"
        return real(old, new)

    monkeypatch.setattr(ingest_mod, "_recover_aliases", run_another_first)
    ingest_mod.ingest(str(vault), str(db), serialize=False)

    assert len(set(built)) == 2
    assert len(_copies(db)) == 1  # the good index was not set aside as corrupt
    assert _rows(db, "SELECT count(*) FROM docs") == [(NOTES + 2,)]
    assert _aliases(db) == ["backprop"]
    assert _leftovers(db) == []


def test_old_files_of_killed_recoveries_are_removed(indexed):
    vault, db = indexed
    old = [Path(f"{db}.rebuild-aaa"), Path(f"{db}.rebuild-aaa-wal")]
    fresh = Path(f"{db}.rebuild-bbb")  # may belong to a recovery still running
    for path in (*old, fresh):
        path.write_bytes(b"half")
    for path in old:
        os.utime(path, (time.time() - 7200,) * 2)
    _zap_page(db, "docs")

    ingest_mod.ingest(str(vault), str(db))

    assert _leftovers(db) == [fresh.name]


@pytest.mark.parametrize("leaf", [0, 2, -1], ids=["first", "middle", "last"])
def test_aliases_outside_a_damaged_page_are_copied(indexed, capsys, leaf):
    vault, db = indexed
    slugs = [f"c{i:03}" for i in range(120)]
    for slug in slugs:
        (vault / "concepts" / f"{slug}.md").write_text(
            f"---\nconcept: {slug}\ntitle: {slug}\n---\n\nBody.\n"
        )
    ingest_mod.ingest(str(vault), str(db))
    conn = sqlite3.connect(db)
    conn.executemany(
        "INSERT INTO concept_aliases (duplicate_slug, canonical_slug, reason, created_by) "
        "VALUES (?, 'backprop', ?, 'tester')",
        [(slug, "r" * 300) for slug in slugs],
    )
    conn.commit()
    # A table b-tree of one level: the root lists its leaves in rowid order.
    root, size = conn.execute(
        "SELECT rootpage, (SELECT page_size FROM pragma_page_size) "
        "FROM sqlite_master WHERE name = 'concept_aliases'"
    ).fetchone()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    data = db.read_bytes()[(root - 1) * size : root * size]
    assert data[0] == 0x05, "expected an interior table page"
    cells = int.from_bytes(data[3:5], "big")
    offsets = [int.from_bytes(data[12 + 2 * i : 14 + 2 * i], "big") for i in range(cells)]
    leaves = [int.from_bytes(data[o : o + 4], "big") for o in offsets]
    leaves.append(int.from_bytes(data[8:12], "big"))
    page = leaves[leaf]
    lost = int.from_bytes(db.read_bytes()[(page - 1) * size + 3 : (page - 1) * size + 5], "big")
    with open(db, "r+b") as f:
        f.seek((page - 1) * size)
        f.write(b"\xa5" * size)

    ingest_mod.ingest(str(vault), str(db))

    assert 0 < lost < 30
    assert len(_aliases(db)) == 121 - lost
    assert "some concept aliases could not be read" in capsys.readouterr().err


@pytest.mark.parametrize("code", [
    sqlite3.SQLITE_BUSY, sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR,
])
@pytest.mark.parametrize("at", ["FROM concept_aliases NOT INDEXED", "SELECT ?1, ?2"])
def test_an_alias_copy_that_may_work_later_stops_the_swap(indexed, monkeypatch, at, code):
    vault, db = indexed
    _zap_page(db, "docs")
    before = db.read_bytes()

    class Failing(sqlite3.Connection):
        def execute(self, sql, *args):
            if at in sql:
                error = sqlite3.OperationalError("failed")
                error.sqlite_errorcode = code
                raise error
            return super().execute(sql, *args)

    connect = sqlite3.connect
    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", lambda *a, **k: connect(*a, **{"factory": Failing, **k}))
        with pytest.raises(ingest_mod.IndexRecoveryError):
            ingest_mod.ingest(str(vault), str(db))

    assert db.read_bytes() == before
    assert _copies(db) == []
    assert _leftovers(db) == []


def test_a_damaged_schema_that_sqlite3_cannot_quote_is_replaced(indexed):
    """The error message holds bytes that are not UTF-8."""
    vault, db = indexed
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA writable_schema=ON")
    conn.execute(
        "UPDATE sqlite_master SET name = CAST(x'ff99' AS TEXT), sql = 'junk' "
        "WHERE name = 'idx_docs_date'"
    )
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    with pytest.raises(UnicodeDecodeError):
        _rows(db, "SELECT 1 FROM docs")

    ingest_mod.ingest(str(vault), str(db))

    assert _rows(db, "PRAGMA integrity_check") == [("ok",)]
    assert _copies(db)


def test_an_out_of_order_alias_table_does_not_loop(indexed, monkeypatch, capsys):
    """A damaged b-tree can answer a seek for later rows with an earlier one."""
    vault, db = indexed
    _zap_page(db, "docs")

    asked = []

    class Rewinding(sqlite3.Connection):
        def execute(self, sql, *args):
            if "FROM concept_aliases" in sql and "LIMIT 1" in sql:
                asked.append(sql)
                assert len(asked) < 10, "the same row is read without end"
                return super().execute("SELECT 1, 'backprop', 'backpropagation', NULL, 't', 'now'")
            return super().execute(sql, *args)

    connect = sqlite3.connect
    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", lambda *a, **k: connect(*a, **{"factory": Rewinding, **k}))
        ingest_mod.ingest(str(vault), str(db))

    assert _aliases(db) == ["backprop"]
    assert "some concept aliases could not be read" in capsys.readouterr().err
