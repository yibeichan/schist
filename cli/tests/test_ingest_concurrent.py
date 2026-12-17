# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""Concurrent reindexes of one database (#928).

Two processes that rebuild the same index used to interleave the DROP/CREATE
statements of schema.sql and fail with "index ... already exists" or "no such
table". These tests run real processes against one file.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from schist.index_contract import INDEX_SCHEMA_VERSION
from schist.ingest import ingest
from schist.sqlite_query import get_db

CLI_DIR = Path(__file__).resolve().parent.parent

# Each worker waits for a shared start time so both enter the schema script
# together, then reindexes `rounds` times. `mode` picks the entry point.
WORKER = textwrap.dedent(
    """
    import sys, time
    sys.path.insert(0, {cli!r})
    from schist.ingest import ingest
    from schist.sqlite_query import get_db
    vault, db, start, rounds, mode = sys.argv[1], sys.argv[2], float(sys.argv[3]), int(sys.argv[4]), sys.argv[5]
    while time.time() < start:
        pass
    for _ in range(rounds):
        if mode == "ingest":
            ingest(vault, db)
        else:
            get_db(vault, db).close()
    """
)


def _make_vault(root: Path, notes: int = 12) -> tuple[Path, Path]:
    vault = root / "vault"
    (vault / "notes").mkdir(parents=True)
    (vault / ".schist").mkdir()
    for i in range(notes):
        (vault / "notes" / f"n{i}.md").write_text(
            f"---\ntitle: Note {i}\ndate: 2026-01-01\nstatus: draft\ntags: [a]\n---\nBody {i}\n"
        )
    return vault, vault / ".schist" / "schist.db"


def _run_pair(vault: Path, db: Path, rounds: int, modes: tuple[str, str]):
    script = WORKER.format(cli=str(CLI_DIR))
    start = time.time() + 1.0
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(vault), str(db), str(start), str(rounds), mode],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for mode in modes
    ]
    results = []
    for p in procs:
        try:
            out, err = p.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            p.kill()
            raise
        results.append((p.returncode, err))
    return results


def _assert_complete(db: Path, notes: int) -> None:
    import sqlite3

    conn = sqlite3.connect(db)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == INDEX_SCHEMA_VERSION
        assert conn.execute("SELECT COUNT(*) FROM docs").fetchone()[0] == notes
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def test_two_processes_reindexing_one_db_both_succeed(tmp_path: Path) -> None:
    vault, db = _make_vault(tmp_path)
    ingest(str(vault), str(db))
    results = _run_pair(vault, db, rounds=6, modes=("ingest", "ingest"))
    assert [(rc, err[-300:]) for rc, err in results if rc != 0] == []
    _assert_complete(db, 12)


def test_reader_waiting_on_a_reindex_does_not_start_its_own(tmp_path: Path) -> None:
    """get_db while another process rebuilds must wait, then find a finished
    index, not start a second ingest on the same file."""
    vault, db = _make_vault(tmp_path)
    ingest(str(vault), str(db))
    results = _run_pair(vault, db, rounds=6, modes=("ingest", "get_db"))
    assert [(rc, err[-300:]) for rc, err in results if rc != 0] == []
    _assert_complete(db, 12)


def test_lock_released_after_failed_ingest(tmp_path: Path, monkeypatch) -> None:
    """A failing ingest must not leave the lock held."""
    import fcntl

    import schist.ingest as ingest_mod

    vault, db = _make_vault(tmp_path)

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(ingest_mod, "_ingest_locked", boom)
    with pytest.raises(RuntimeError):
        ingest(str(vault), str(db))
    fd = os.open(ingest_mod.reindex_lock_path(str(db)), os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises if still held
    finally:
        os.close(fd)


def test_get_db_waits_for_the_running_rebuild_and_skips_its_own(tmp_path: Path) -> None:
    """An index that looks unfinished only because a rebuild is running: the
    reader waits for the lock, finds the finished index and does not ingest."""
    import threading
    from unittest.mock import patch

    from schist.ingest import reindex_lock

    vault, db = _make_vault(tmp_path)
    held = threading.Event()

    def rebuild() -> None:
        with reindex_lock(str(db)):
            held.set()
            time.sleep(0.5)
            ingest_unlocked_done.append(True)
            import schist.ingest as m
            m._ingest_locked(str(vault), str(db))

    ingest_unlocked_done: list[bool] = []
    t = threading.Thread(target=rebuild)
    t.start()
    assert held.wait(5)
    with patch("schist.sqlite_query._run_ingest") as run_ingest:
        conn = get_db(str(vault), str(db))
        conn.close()
    t.join()
    run_ingest.assert_not_called()
    _assert_complete(db, 12)


def _lock_is_held_elsewhere(db: Path) -> bool:
    """Probe from a second descriptor: flock conflicts across descriptors even
    within one process."""
    import fcntl

    import schist.ingest as m

    fd = os.open(m.reindex_lock_path(str(db)), os.O_RDWR | os.O_CREAT)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    finally:
        os.close(fd)


def test_failed_ingest_cleanup_runs_while_the_lock_is_still_held(tmp_path: Path) -> None:
    """_run_ingest deletes the partial DB after a failed ingest. A waiter that
    took the lock between the failure and the unlink would lose its files."""
    from unittest.mock import patch

    from schist.sqlite_query import _run_ingest

    vault, db = _make_vault(tmp_path)
    held_at_unlink: list[bool] = []
    real_unlink = os.unlink

    def spy(path, *a, **kw):
        if str(path) == str(db):
            held_at_unlink.append(_lock_is_held_elsewhere(db))
        return real_unlink(path, *a, **kw)

    def failing_ingest(*args, **kwargs):
        db.write_bytes(b"partial")
        raise RuntimeError("boom")

    with patch("schist.ingest.ingest", failing_ingest), \
         patch("schist.sqlite_query.os.unlink", spy), \
         pytest.raises(RuntimeError):
        _run_ingest(str(vault), str(db))
    assert held_at_unlink == [True]
    assert not db.exists()


def test_reindex_lock_is_reentrant_in_process(tmp_path: Path) -> None:
    from schist.ingest import reindex_lock

    db = tmp_path / "x.db"
    with reindex_lock(str(db)):
        with reindex_lock(str(db), timeout=1):
            assert _lock_is_held_elsewhere(db)
        assert _lock_is_held_elsewhere(db)  # inner exit keeps the outer hold
    assert not _lock_is_held_elsewhere(db)


def test_reindex_lock_times_out_for_another_thread(tmp_path: Path) -> None:
    import threading

    from schist.ingest import ReindexLockTimeout, reindex_lock

    db = tmp_path / "x.db"
    held, release = threading.Event(), threading.Event()

    def holder() -> None:
        with reindex_lock(str(db)):
            held.set()
            release.wait(5)

    t = threading.Thread(target=holder)
    t.start()
    assert held.wait(5)
    try:
        with pytest.raises(ReindexLockTimeout):
            with reindex_lock(str(db), timeout=0.2):
                pass
    finally:
        release.set()
        t.join()


def test_get_db_falls_back_with_a_warning_when_the_wait_times_out(tmp_path: Path, capsys) -> None:
    import threading
    from unittest.mock import patch

    from schist.ingest import reindex_lock

    vault, db = _make_vault(tmp_path)
    held, release = threading.Event(), threading.Event()

    def holder() -> None:
        with reindex_lock(str(db)):
            held.set()
            release.wait(10)

    t = threading.Thread(target=holder)
    t.start()
    assert held.wait(5)
    try:
        with patch("schist.sqlite_query.REINDEX_WAIT_SECONDS", 0.2), \
             patch("schist.sqlite_query._run_ingest") as run_ingest:
            get_db(str(vault), str(db)).close()
    finally:
        release.set()
        t.join()
    run_ingest.assert_called_once_with(str(vault), str(db), serialize=False)
    assert "rebuilding without it" in capsys.readouterr().err


def test_unserialized_rebuild_warns_once(tmp_path: Path, capsys, monkeypatch) -> None:
    import schist.ingest as m

    monkeypatch.setattr(m, "_unserialized_warned", False)
    missing = tmp_path / "no-such-dir" / "x.db"  # lock file cannot be created
    for _ in range(2):
        with m.reindex_lock(str(missing)):
            pass
    err = capsys.readouterr().err
    assert err.count("not serialized") == 1


def test_rebuild_index_holds_the_lock_for_the_whole_rebuild(tmp_path: Path) -> None:
    from unittest.mock import patch

    from schist.sync import _rebuild_index

    vault, db = _make_vault(tmp_path)
    ingest(str(vault), str(db))
    seen: list[bool] = []
    real_ingest = ingest

    def spy_ingest(v, d, serialize=True):
        seen.append(_lock_is_held_elsewhere(db))
        return real_ingest(v, d, serialize=serialize)

    with patch("schist.ingest.ingest", spy_ingest), \
         patch("schist.sync._preserve_side_tables",
               side_effect=lambda *a: seen.append(_lock_is_held_elsewhere(db))):
        _rebuild_index(str(vault), str(db))
    assert seen == [True, True]
    _assert_complete(db, 12)


def test_reindex_lock_state_is_shared_across_symlinked_spellings(tmp_path: Path) -> None:
    """A symlinked path must not take the flock through a second state, which
    would block against this process's own hold."""
    from schist.ingest import reindex_lock

    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    with reindex_lock(str(real / "x.db")):
        with reindex_lock(str(link / "x.db"), timeout=1):
            pass
