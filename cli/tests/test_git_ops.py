# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for schist.git_ops.

Focused on the subprocess-timeout hardening (#256) and its #364 refinement:
commit() must not hang forever when the synchronous post-commit ingest hook
stalls, a timeout must surface as a clean tuple rather than an exception —
and a hook stall AFTER the branch ref moved must report (True, warning),
never a false failure, with the whole hook process group killed rather than
orphaned (mirrors git-writer.ts #336/#355).
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from schist import git_ops, sync


class _FakeProc:
    """Stand-in for the Popen'd `git commit`: succeed, stall, or stall-once."""

    def __init__(self, timeout_on_first: bool = False, record: list | None = None):
        self.pid = 424242
        self.returncode = 0
        self._timeout_on_first = timeout_on_first
        self._calls = 0
        self._record = record if record is not None else []

    def communicate(self, timeout=None):
        self._calls += 1
        self._record.append(timeout)
        if self._timeout_on_first and self._calls == 1:
            raise subprocess.TimeoutExpired(cmd=["git", "commit"], timeout=timeout)
        return "", ""


def test_commit_passes_timeout_to_subprocess():
    """git add / rev-parse (run) and git commit (communicate) are all bounded."""
    run_calls = []
    communicate_timeouts: list = []

    def _record(*args, **kwargs):
        run_calls.append((args[0], kwargs.get("timeout")))
        return subprocess.CompletedProcess(args[0], 0, stdout="abc123\n", stderr="")

    with patch("schist.git_ops.subprocess.run", side_effect=_record), \
         patch("schist.git_ops.subprocess.Popen",
               return_value=_FakeProc(record=communicate_timeouts)):
        ok, _ = git_ops.commit("/tmp/vault", "msg")

    assert ok is True
    # Every git invocation carried a positive timeout — none unbounded.
    assert run_calls, "expected git subprocess calls"
    for argv, timeout in run_calls:
        assert timeout is not None and timeout > 0, f"{argv} ran with no timeout"
    assert communicate_timeouts == [git_ops.COMMIT_TIMEOUT]


def test_commit_returns_false_on_timeout_without_raising():
    """A stalled commit whose ref did NOT move returns (False, message), never
    propagates — and SIGKILLs the whole process group, not just git."""
    killed = []

    def _same_head(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 0, stdout="samesha\n", stderr="")

    with patch("schist.git_ops.subprocess.run", side_effect=_same_head), \
         patch("schist.git_ops.subprocess.Popen",
               return_value=_FakeProc(timeout_on_first=True)), \
         patch("schist.git_ops.os.killpg",
               side_effect=lambda pgid, sig: killed.append((pgid, sig))):
        ok, msg = git_ops.commit("/tmp/vault", "msg")

    assert ok is False
    assert "timed out" in msg
    assert killed == [(424242, signal.SIGKILL)]


def test_commit_true_when_ref_moved_but_hook_stalled():
    """#364: git updates the branch ref BEFORE the post-commit hook runs, so a
    hook stall fires the timeout on a commit that already landed. Returning
    False made `schist add`/`link` report an error — and sync push retry —
    for a write that succeeded."""
    heads = iter(["oldsha\n", "newsha\n"])

    def _run(*args, **kwargs):
        argv = args[0]
        if argv[1] == "rev-parse":
            return subprocess.CompletedProcess(argv, 0, stdout=next(heads), stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    with patch("schist.git_ops.subprocess.run", side_effect=_run), \
         patch("schist.git_ops.subprocess.Popen",
               return_value=_FakeProc(timeout_on_first=True)), \
         patch("schist.git_ops.os.killpg", side_effect=lambda pgid, sig: None):
        ok, msg = git_ops.commit("/tmp/vault", "msg")

    assert ok is True
    assert "index may lag" in msg
    # Callers (commands.py add/link, sync.py push) surface the warning by
    # matching this prefix — the message must keep starting with it.
    assert msg.startswith(git_ops.HOOK_STALL_WARNING_PREFIX)


# ---------------------------------------------------------------------------
# commit() against a real repo with real hooks (#364 end-to-end)
# ---------------------------------------------------------------------------


def _init_repo(path) -> None:
    subprocess.run(["git", "init", "-q", str(path)], check=True, capture_output=True)
    for k, v in (("user.email", "test@test"), ("user.name", "test")):
        subprocess.run(["git", "-C", str(path), "config", k, v],
                       check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "commit", "-q", "--allow-empty",
                    "-m", "seed", "--no-verify"], check=True, capture_output=True)


def _head(path) -> str:
    return subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"],
                          check=True, capture_output=True, text=True).stdout.strip()


def _write_hook(path, name: str, body: str) -> None:
    hook = path / ".git" / "hooks" / name
    hook.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    hook.chmod(0o755)


def test_commit_real_stalled_post_commit_hook_reports_success_and_kills_chain(
    tmp_path, monkeypatch
) -> None:
    """The empirical #364 repro as a regression test: a post-commit hook that
    outlives the timeout must yield (True, warning) because the commit landed,
    return promptly (the old run() reap blocked on the pipe the orphan held
    open for the hook's FULL runtime), and leave no orphaned hook process."""
    _init_repo(tmp_path)
    _write_hook(tmp_path, "post-commit", "echo $$ > hookpid\nsleep 8\n")
    (tmp_path / "note.md").write_text("hello\n", encoding="utf-8")
    monkeypatch.setattr(git_ops, "COMMIT_TIMEOUT", 1)

    pre = _head(tmp_path)
    t0 = time.monotonic()
    ok, msg = git_ops.commit(str(tmp_path), "test commit")
    elapsed = time.monotonic() - t0

    assert ok is True
    assert "index may lag" in msg
    assert _head(tmp_path) != pre, "commit should have landed before the stall"
    assert elapsed < 6, f"reap blocked on the orphan's pipe for {elapsed:.1f}s"

    # The hook chain was killed with the group — poll briefly for the SIGKILL
    # to land and the reparented sh to be reaped.
    hook_pid = int((tmp_path / "hookpid").read_text().strip())
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        try:
            os.kill(hook_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(hook_pid, signal.SIGKILL)  # don't leak it past the test
        raise AssertionError("stalled hook survived commit()'s group kill")


def test_commit_real_stalled_pre_commit_hook_is_a_true_failure(
    tmp_path, monkeypatch
) -> None:
    """A stall BEFORE the ref moves (pre-commit) is a genuine failure: HEAD
    unchanged, so the re-check must NOT flip it to success."""
    _init_repo(tmp_path)
    _write_hook(tmp_path, "pre-commit", "sleep 8\n")
    (tmp_path / "note.md").write_text("hello\n", encoding="utf-8")
    monkeypatch.setattr(git_ops, "COMMIT_TIMEOUT", 1)

    pre = _head(tmp_path)
    ok, msg = git_ops.commit(str(tmp_path), "test commit")

    assert ok is False
    assert "timed out" in msg
    assert _head(tmp_path) == pre


def _timeout(argv, kwargs):
    raise subprocess.TimeoutExpired(cmd=argv, timeout=kwargs.get("timeout"))


def test_sync_path_git_calls_all_carry_timeouts(tmp_path):
    """#314: every git call in the spoke-sync hot path must be bounded."""
    calls = []

    def _record(*args, **kwargs):
        calls.append((args[0], kwargs.get("timeout")))
        # `status --porcelain -z` is read as bytes (#698); every other call as text.
        out = b"" if "-z" in args[0] else "main\n"
        return subprocess.CompletedProcess(args[0], 0, stdout=out, stderr="")

    with patch("schist.git_ops.subprocess.run", side_effect=_record):
        git_ops.current_branch(str(tmp_path))
        git_ops.has_uncommitted_changes(str(tmp_path))
        git_ops.has_unpushed_commits(str(tmp_path))
        git_ops.stage_scope_files(str(tmp_path), "research")
        git_ops._global_scope_targets(str(tmp_path))

    assert calls, "expected git subprocess calls"
    for argv, timeout in calls:
        assert timeout is not None and timeout > 0, f"{argv} ran with no timeout"


def test_current_branch_returns_empty_on_timeout():
    """'' flows into has_unpushed_commits' detached-HEAD conservative path."""
    with patch("schist.git_ops.subprocess.run",
               side_effect=lambda *a, **k: _timeout(a[0], k)):
        assert git_ops.current_branch("/tmp/vault") == ""


def test_pull_fails_fast_when_branch_unknown():
    """#325: '' as a refspec can silently resolve to the remote's default
    branch (exit 0) — neither the fetch nor the rebase step may pass it on."""
    calls = []

    def _branch_stalls_rest_records(*args, **kwargs):
        argv = args[0]
        if argv[1] == "branch":
            raise subprocess.TimeoutExpired(cmd=argv, timeout=kwargs.get("timeout"))
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    with patch("schist.git_ops.subprocess.run", side_effect=_branch_stalls_rest_records):
        fetched_ok, _out, fetched = sync._fetch_before_pull("/tmp/vault")
        ok, msg = git_ops.rebase_onto_fetched("/tmp/vault", fetched_branch=fetched)

    assert (fetched_ok, fetched) == (True, None)
    assert ok is False
    assert "Could not determine current branch" in msg
    assert not any("fetch" in argv or "rebase" in argv for argv in calls), \
        "git must not run with an empty refspec"


def test_push_fails_fast_when_branch_unknown():
    """#325: '' as refspec is 'fatal: invalid refspec' (or a silent no-op on
    older gits) — surface the real cause instead."""
    calls = []

    def _branch_stalls_rest_records(*args, **kwargs):
        argv = args[0]
        if argv[1] == "branch":
            raise subprocess.TimeoutExpired(cmd=argv, timeout=kwargs.get("timeout"))
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    with patch("schist.git_ops.subprocess.run", side_effect=_branch_stalls_rest_records):
        ok, msg = git_ops.push("/tmp/vault")

    assert ok is False
    assert "Could not determine current branch" in msg
    assert not any("push" in argv for argv in calls), "git push must not run with an empty refspec"


def test_has_uncommitted_changes_true_on_timeout():
    with patch("schist.git_ops.subprocess.run",
               side_effect=lambda *a, **k: _timeout(a[0], k)):
        assert git_ops.has_uncommitted_changes("/tmp/vault") is True


def test_has_uncommitted_changes_true_on_nonzero_returncode():
    """#467: a failed `git status` prints nothing, so the old
    bool(stdout.strip()) read a corrupt repo as 'no changes' and sync_push
    silently pushed nothing. Answer conservatively, like has_unpushed_commits.
    """
    failed = subprocess.CompletedProcess(
        ["git", "status", "--porcelain"], 128,
        stdout="", stderr="fatal: not a git repository\n",
    )
    with patch("schist.git_ops.subprocess.run", return_value=failed):
        assert git_ops.has_uncommitted_changes("/tmp/vault") is True


def test_has_uncommitted_changes_false_on_clean_repo():
    """The conservative path must not swallow the genuine 'clean' answer."""
    clean = subprocess.CompletedProcess(
        ["git", "status", "--porcelain"], 0, stdout="", stderr="",
    )
    with patch("schist.git_ops.subprocess.run", return_value=clean):
        assert git_ops.has_uncommitted_changes("/tmp/vault") is False


def test_has_unpushed_commits_true_on_rev_list_timeout():
    def _branch_ok_revlist_stalls(*args, **kwargs):
        argv = args[0]
        if argv[1] == "branch":
            return subprocess.CompletedProcess(argv, 0, stdout="main\n", stderr="")
        raise subprocess.TimeoutExpired(cmd=argv, timeout=kwargs.get("timeout"))

    with patch("schist.git_ops.subprocess.run", side_effect=_branch_ok_revlist_stalls):
        assert git_ops.has_unpushed_commits("/tmp/vault") is True


def test_stage_scope_files_clean_message_on_timeout():
    with patch("schist.git_ops.subprocess.run",
               side_effect=lambda *a, **k: _timeout(a[0], k)):
        ok, msg = git_ops.stage_scope_files("/tmp/vault", "research")

    assert ok is False
    assert "timed out" in msg


def test_global_scope_targets_skips_stalled_dir(tmp_path):
    """A stalled ls-files skips that directory instead of hanging the sync."""
    with patch("schist.git_ops.subprocess.run",
               side_effect=lambda *a, **k: _timeout(a[0], k)):
        targets = git_ops._global_scope_targets(str(tmp_path))

    assert targets == []


# ---------------------------------------------------------------------------
# setup_sparse_checkout (#345)
# ---------------------------------------------------------------------------


def test_setup_sparse_checkout_calls_all_carry_timeouts():
    """#345: init --cone, set <scope>, and checkout must all be bounded —
    each can hang forever on a stale index.lock or NFS stall."""
    calls = []

    def _record(*args, **kwargs):
        calls.append((args[0], kwargs.get("timeout")))
        return subprocess.CompletedProcess(args[0], 0, stdout="", stderr="")

    with patch("schist.git_ops.subprocess.run", side_effect=_record):
        ok, _ = git_ops.setup_sparse_checkout("/tmp/vault", "research")

    assert ok is True
    assert len(calls) == 3, "expected sparse-checkout init/set + checkout"
    for argv, timeout in calls:
        assert timeout is not None and timeout > 0, f"{argv} ran with no timeout"
    # #354 review: the config ops (init/set) are lock-shaped → 30s; the final
    # `git checkout` materializes the whole scope worktree (bulk I/O) → the
    # 120s clone/commit ceiling, so a large NFS/Lustre vault doesn't fail it.
    by_op = {argv[1]: timeout for argv, timeout in calls}
    assert by_op["sparse-checkout"] == 30
    assert by_op["checkout"] == 120


class TestSetupSparseCheckoutGlobal:
    """#786 — `global` is a logical scope, not a directory: the cone must be
    the content directories, or a `--scope global` spoke checks out nothing."""

    @staticmethod
    def _run_recording(committed_yaml):
        calls = []

        def run(argv, **kwargs):
            calls.append(list(argv))
            if argv[:2] == ["git", "show"]:
                if committed_yaml is None:
                    return subprocess.CompletedProcess(argv, 128, stdout=b"", stderr=b"missing")
                return subprocess.CompletedProcess(argv, 0, stdout=committed_yaml, stderr=b"")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        return calls, run

    @staticmethod
    def _cone(calls):
        sets = [c for c in calls if c[:3] == ["git", "sparse-checkout", "set"]]
        assert len(sets) == 1, calls
        return sets[0][3:]

    def test_cone_is_the_packaged_directories_not_the_word_global(self):
        calls, run = self._run_recording(None)
        with patch("schist.git_ops.subprocess.run", side_effect=run):
            ok, _ = git_ops.setup_sparse_checkout("/tmp/vault", "global")

        assert ok is True
        cone = self._cone(calls)
        assert "global" not in cone
        assert cone == git_ops._global_scope_dirs()
        assert len(cone) > 1

    def test_cone_is_the_committed_schist_yaml_directories(self):
        """The clone has no checkout yet, so HEAD's schist.yaml decides (#734)."""
        calls, run = self._run_recording(b"directories:\n  - lab\n  - notes/\n")
        with patch("schist.git_ops.subprocess.run", side_effect=run):
            ok, _ = git_ops.setup_sparse_checkout("/tmp/vault", "global")

        assert ok is True
        assert self._cone(calls) == ["lab", "notes"]
        assert ["git", "show", "HEAD:schist.yaml"] in calls

    def test_a_named_scope_stays_a_single_directory(self):
        calls, run = self._run_recording(None)
        with patch("schist.git_ops.subprocess.run", side_effect=run):
            git_ops.setup_sparse_checkout("/tmp/vault", "research")

        assert self._cone(calls) == ["research"]
        assert not any(c[:2] == ["git", "show"] for c in calls)


def test_setup_sparse_checkout_returns_false_on_timeout():
    """A stalled first call surfaces as (False, message), never an exception."""
    with patch("schist.git_ops.subprocess.run",
               side_effect=lambda *a, **k: _timeout(a[0], k)):
        ok, msg = git_ops.setup_sparse_checkout("/tmp/vault", "research")

    assert ok is False
    assert "timed out" in msg


def test_setup_sparse_checkout_timeout_mid_sequence():
    """Timeout on the final `git checkout` (after sparse-checkout succeeded)
    takes the same clean (False, message) path."""
    def _checkout_stalls(*args, **kwargs):
        argv = args[0]
        if argv[1] == "checkout":
            raise subprocess.TimeoutExpired(cmd=argv, timeout=kwargs.get("timeout"))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    with patch("schist.git_ops.subprocess.run", side_effect=_checkout_stalls):
        ok, msg = git_ops.setup_sparse_checkout("/tmp/vault", "research")

    assert ok is False
    assert "timed out" in msg


# ---------------------------------------------------------------------------
# rebase cleanup-abort bounds (#321)
# ---------------------------------------------------------------------------


def test_rebase_abort_bounded_and_abort_timeout_keeps_rebase_error():
    """#321: the best-effort `rebase --abort` after a failed rebase carries a
    timeout, and its own stall must not mask the original failure."""
    abort_calls = []

    def _rebase_fails_abort_stalls(*args, **kwargs):
        argv = args[0]
        if argv[1] == "branch":
            return subprocess.CompletedProcess(argv, 0, stdout="main\n", stderr="")
        if argv[1] == "rebase" and "--abort" not in argv:
            return subprocess.CompletedProcess(
                argv, 1, stdout="", stderr="CONFLICT (content): Merge conflict in a.md"
            )
        abort_calls.append((argv, kwargs.get("timeout")))
        raise subprocess.TimeoutExpired(cmd=argv, timeout=kwargs.get("timeout"))

    with patch("schist.git_ops.subprocess.run", side_effect=_rebase_fails_abort_stalls):
        ok, msg = git_ops.rebase_onto_fetched("/tmp/vault")

    assert ok is False
    assert "CONFLICT" in msg
    assert abort_calls, "expected a rebase --abort attempt"
    argv, timeout = abort_calls[0]
    assert argv[1:3] == ["rebase", "--abort"]
    assert timeout is not None and timeout > 0


def test_rebase_timeout_then_abort_timeout_does_not_raise():
    """Rebase stalls AND the cleanup abort stalls — still a clean (False, msg)."""
    def _all_stall_except_branch(*args, **kwargs):
        argv = args[0]
        if argv[1] == "branch":
            return subprocess.CompletedProcess(argv, 0, stdout="main\n", stderr="")
        raise subprocess.TimeoutExpired(cmd=argv, timeout=kwargs.get("timeout"))

    with patch("schist.git_ops.subprocess.run", side_effect=_all_stall_except_branch):
        ok, msg = git_ops.rebase_onto_fetched("/tmp/vault")

    assert ok is False
    assert "timed out" in msg
    assert git_ops.PULL_ABORT_FAILED_MARKER in msg


# ---------------------------------------------------------------------------
# .gitignore vs scope content (#361)
# ---------------------------------------------------------------------------


def _commit_all(path, msg: str) -> None:
    subprocess.run(["git", "-C", str(path), "add", "-A", "-f"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", msg,
                    "--no-verify"], check=True, capture_output=True)


def test_stage_scope_files_fails_loudly_on_ignored_scope_files(tmp_path) -> None:
    """#361: `git add -- research/` skips .gitignore-matched notes with exit 0
    and no output — the guard must turn that silent drop into a hard error
    that names the files."""
    _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text("research/secret*.md\n", encoding="utf-8")
    _commit_all(tmp_path, "hub gitignore")

    (tmp_path / "research").mkdir()
    (tmp_path / "research" / "secret-plan.md").write_text("hidden\n", encoding="utf-8")
    (tmp_path / "research" / "normal.md").write_text("visible\n", encoding="utf-8")

    ok, msg = git_ops.stage_scope_files(str(tmp_path), "research")

    assert ok is False
    assert "research/secret-plan.md" in msg
    assert "never reach the hub" in msg
    # The visible note still staged — nothing is lost once the operator
    # fixes the .gitignore and the next push picks everything up.
    staged = subprocess.run(
        ["git", "-C", str(tmp_path), "diff", "--cached", "--name-only"],
        check=True, capture_output=True, text=True,
    ).stdout
    assert "research/normal.md" in staged


def test_stage_scope_files_ok_when_ignores_do_not_touch_scope(tmp_path) -> None:
    """The expected vault .gitignore (`.schist/`, #354) matches nothing under
    a content scope — the guard must not fire on it."""
    _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text(".schist/\n", encoding="utf-8")
    _commit_all(tmp_path, "hub gitignore")

    (tmp_path / ".schist").mkdir()
    (tmp_path / ".schist" / "schist.db").write_text("x", encoding="utf-8")
    (tmp_path / "research").mkdir()
    (tmp_path / "research" / "note.md").write_text("ok\n", encoding="utf-8")

    ok, msg = git_ops.stage_scope_files(str(tmp_path), "research")
    assert ok is True, msg


def test_commit_stages_note_path_beginning_with_dash(tmp_path) -> None:
    """#428: a note path starting with `-` (e.g. a vault-root `-inbox.md` reached
    via `schist link --source=-inbox.md`) must be committed, not parsed as a git
    option. Without the `--` end-of-options separator, `git add -inbox.md` treats
    `-i…` as a switch — erroring out and leaving the edge written but uncommitted."""
    _init_repo(tmp_path)
    note = tmp_path / "-inbox.md"
    note.write_text("---\ntitle: Inbox\n---\n\n## Connections\n\n- related: notes/x.md\n",
                    encoding="utf-8")

    ok, out = git_ops.commit(str(tmp_path), "add edge to -inbox", ["-inbox.md"])

    assert ok is True, out
    tracked = subprocess.run(
        ["git", "-C", str(tmp_path), "ls-files", "--", "-inbox.md"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    assert tracked == "-inbox.md"


def test_ignored_scope_files_detects_ignored_only_change(tmp_path) -> None:
    """#361 permanent-drop corner: when the ignored note is the ONLY change,
    `git status --porcelain` is empty (has_uncommitted_changes -> False), so
    sync_push consults this guard directly to avoid no-opping forever."""
    _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text("research/secret*.md\n", encoding="utf-8")
    _commit_all(tmp_path, "hub gitignore")

    (tmp_path / "research").mkdir()
    (tmp_path / "research" / "secret-only.md").write_text("hidden\n", encoding="utf-8")

    assert git_ops.has_uncommitted_changes(str(tmp_path)) is False
    assert git_ops.ignored_scope_files(str(tmp_path), "research") == (
        ["research/secret-only.md"], []
    )


def test_ignored_scope_files_empty_on_probe_timeout() -> None:
    """Availability over strictness: a stalled probe must not block sync."""
    with patch("schist.git_ops.subprocess.run",
               side_effect=lambda *a, **k: _timeout(a[0], k)):
        assert git_ops.ignored_scope_files("/tmp/vault", "research") == ([], [])


# ---------------------------------------------------------------------------
# Junk-file allowlist in the ignore guard (#388)
# ---------------------------------------------------------------------------


def test_stage_scope_files_warns_and_skips_junk_only_ignored(tmp_path) -> None:
    """#388: a hub admin ignoring `.DS_Store` must not brick every macOS
    spoke — junk-allowlisted ignored files warn and staging succeeds."""
    _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text(".DS_Store\n", encoding="utf-8")
    _commit_all(tmp_path, "hub gitignore")

    (tmp_path / "research").mkdir()
    (tmp_path / "research" / ".DS_Store").write_text("finder\n", encoding="utf-8")
    (tmp_path / "research" / "note.md").write_text("visible\n", encoding="utf-8")

    ok, msg = git_ops.stage_scope_files(str(tmp_path), "research")

    assert ok is True
    assert msg.startswith(git_ops.JUNK_SKIP_WARNING_PREFIX)
    assert "research/.DS_Store" in msg
    staged = subprocess.run(
        ["git", "-C", str(tmp_path), "diff", "--cached", "--name-only"],
        check=True, capture_output=True, text=True,
    ).stdout
    assert "research/note.md" in staged


def test_stage_scope_files_hard_fails_when_real_note_ignored_beside_junk(tmp_path) -> None:
    """#388: the junk allowlist must not soften the #361 guard — a non-junk
    ignored file still hard-fails even when junk is present too."""
    _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text(
        ".DS_Store\nresearch/secret*.md\n", encoding="utf-8"
    )
    _commit_all(tmp_path, "hub gitignore")

    (tmp_path / "research").mkdir()
    (tmp_path / "research" / ".DS_Store").write_text("finder\n", encoding="utf-8")
    (tmp_path / "research" / "secret-plan.md").write_text("hidden\n", encoding="utf-8")

    ok, msg = git_ops.stage_scope_files(str(tmp_path), "research")

    assert ok is False
    assert "research/secret-plan.md" in msg
    assert "never reach the hub" in msg
    # The error names only the blocking file — junk isn't the problem.
    assert ".DS_Store" not in msg


def test_ignored_scope_files_partitions_junk_basenames(tmp_path) -> None:
    """Every allowlisted basename pattern (incl. trailing-tilde backups)
    lands in the junk bucket; a real note lands in blocking."""
    _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text(
        ".DS_Store\nThumbs.db\ndesktop.ini\n*~\nresearch/secret*.md\n",
        encoding="utf-8",
    )
    _commit_all(tmp_path, "hub gitignore")

    (tmp_path / "research").mkdir()
    for junk in (".DS_Store", "Thumbs.db", "desktop.ini", "note.md~"):
        (tmp_path / "research" / junk).write_text("x\n", encoding="utf-8")
    (tmp_path / "research" / "secret-plan.md").write_text("hidden\n", encoding="utf-8")

    blocking, junk = git_ops.ignored_scope_files(str(tmp_path), "research")

    assert blocking == ["research/secret-plan.md"]
    assert sorted(junk) == [
        "research/.DS_Store",
        "research/Thumbs.db",
        "research/desktop.ini",
        "research/note.md~",
    ]


def test_junk_only_ignored_does_not_trigger_auto_commit(tmp_path) -> None:
    """#388: junk never syncs by design, so a spoke whose ONLY change is a
    Finder-created .DS_Store has nothing to commit — the sync_push trigger
    (blocking list) must stay empty."""
    _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text(".DS_Store\n", encoding="utf-8")
    _commit_all(tmp_path, "hub gitignore")

    (tmp_path / "research").mkdir()
    (tmp_path / "research" / ".DS_Store").write_text("finder\n", encoding="utf-8")

    assert git_ops.has_uncommitted_changes(str(tmp_path)) is False
    assert git_ops.ignored_scope_files(str(tmp_path), "research") == (
        [], ["research/.DS_Store"]
    )


def test_junk_lookalike_excluded_by_content_rule_stays_blocking(tmp_path) -> None:
    """#388 review regression: junk classification must be by CAUSE, not
    name. `secret*` (a content-targeting rule — the #361 threat model)
    excluding `research/secret-plan~` must hard-fail even though the
    basename matches the `*~` allowlist entry."""
    _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text("secret*\n", encoding="utf-8")
    _commit_all(tmp_path, "hub gitignore")

    (tmp_path / "research").mkdir()
    (tmp_path / "research" / "secret-plan~").write_text("a real note\n", encoding="utf-8")

    blocking, junk = git_ops.ignored_scope_files(str(tmp_path), "research")
    assert blocking == ["research/secret-plan~"]
    assert junk == []

    ok, msg = git_ops.stage_scope_files(str(tmp_path), "research")
    assert ok is False
    assert "research/secret-plan~" in msg
    assert "never reach the hub" in msg


def test_tilde_backup_excluded_by_tilde_rule_is_junk(tmp_path) -> None:
    """The companion positive case: `*~` excluding `note.md~` IS junk —
    warn, skip, and stage the visible note."""
    _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text("*~\n", encoding="utf-8")
    _commit_all(tmp_path, "hub gitignore")

    (tmp_path / "research").mkdir()
    (tmp_path / "research" / "note.md~").write_text("backup\n", encoding="utf-8")
    (tmp_path / "research" / "note.md").write_text("visible\n", encoding="utf-8")

    ok, msg = git_ops.stage_scope_files(str(tmp_path), "research")

    assert ok is True
    assert msg.startswith(git_ops.JUNK_SKIP_WARNING_PREFIX)
    assert "research/note.md~" in msg
    staged = subprocess.run(
        ["git", "-C", str(tmp_path), "diff", "--cached", "--name-only"],
        check=True, capture_output=True, text=True,
    ).stdout
    assert "research/note.md" in staged


def test_anchored_junk_patterns_still_confirm_junk(tmp_path) -> None:
    """`**/.DS_Store` and `/Thumbs.db` are junk-shaped after prefix
    normalization; a path-qualified content-ish rule like
    `research/desktop.ini` is NOT (the admin targeted a specific path —
    stay loud)."""
    _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text(
        "**/.DS_Store\nresearch/desktop.ini\n", encoding="utf-8"
    )
    _commit_all(tmp_path, "hub gitignore")

    (tmp_path / "research").mkdir()
    (tmp_path / "research" / ".DS_Store").write_text("finder\n", encoding="utf-8")
    (tmp_path / "research" / "desktop.ini").write_text("x\n", encoding="utf-8")

    blocking, junk = git_ops.ignored_scope_files(str(tmp_path), "research")
    assert blocking == ["research/desktop.ini"]
    assert junk == ["research/.DS_Store"]


def test_check_ignore_failure_keeps_candidates_blocking(tmp_path) -> None:
    """#388: if the check-ignore attribution probe fails, junk candidates
    must fall back to BLOCKING (loud) — ignored files are already KNOWN to
    exist, so guessing 'junk' would be a silent drop."""
    _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text(".DS_Store\n", encoding="utf-8")
    _commit_all(tmp_path, "hub gitignore")

    (tmp_path / "research").mkdir()
    (tmp_path / "research" / ".DS_Store").write_text("finder\n", encoding="utf-8")

    real_run = subprocess.run

    def stall_check_ignore(cmd, **kwargs):
        if "check-ignore" in cmd:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout"))
        return real_run(cmd, **kwargs)

    with patch("schist.git_ops.subprocess.run", side_effect=stall_check_ignore):
        blocking, junk = git_ops.ignored_scope_files(str(tmp_path), "research")

    assert blocking == ["research/.DS_Store"]
    assert junk == []


# ---------------------------------------------------------------------------
# push() vs stalled pre-receive hook chain (#379)
# ---------------------------------------------------------------------------


def test_push_real_stalled_pre_receive_hook_kills_chain(
    tmp_path, monkeypatch
) -> None:
    """The empirical #379 repro as a regression test: a pre-receive hook that
    outlives PUSH_TIMEOUT must not leave git-receive-pack + the hook chain
    orphaned — plain run(timeout=) killed only the push client."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)],
                   check=True, capture_output=True)
    hook = origin / "hooks" / "pre-receive"
    hook.write_text(f"#!/bin/sh\necho $$ > {tmp_path}/hookpid\nsleep 60\n",
                    encoding="utf-8")
    hook.chmod(0o755)

    vault = tmp_path / "vault"
    vault.mkdir()
    _init_repo(vault)
    subprocess.run(["git", "-C", str(vault), "remote", "add", "origin",
                    str(origin)], check=True, capture_output=True)
    (vault / "note.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(vault), "add", "note.md"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(vault), "commit", "-q", "-m", "n",
                    "--no-verify"], check=True, capture_output=True)
    monkeypatch.setattr(git_ops, "PUSH_TIMEOUT", 1)

    t0 = time.monotonic()
    ok, msg = git_ops.push(str(vault))
    elapsed = time.monotonic() - t0

    assert ok is False
    assert "timed out after 1s" in msg
    assert elapsed < 8, f"push reap blocked for {elapsed:.1f}s"

    hook_pid = int((tmp_path / "hookpid").read_text().strip())
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        try:
            os.kill(hook_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(hook_pid, signal.SIGKILL)  # don't leak it past the test
        raise AssertionError("stalled pre-receive hook survived push()'s group kill")


def test_run_group_killable_takes_grandchildren_with_the_group(tmp_path) -> None:
    """The shared helper's contract: on timeout the WHOLE process group dies,
    not just the direct child — the seed-push path (#379) relies on this via
    sync._build_hub_in_staging's run() closure."""
    pidfile = tmp_path / "grandchild"
    with pytest.raises(subprocess.TimeoutExpired):
        git_ops.run_group_killable(
            ["/bin/sh", "-c", f"sleep 60 & echo $! > {pidfile}; wait"],
            cwd=str(tmp_path), timeout=1,
        )
    grandchild = int(pidfile.read_text().strip())
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(grandchild, signal.SIGKILL)
        raise AssertionError("grandchild survived the group kill")


class TestGlobalScopeDirsFallback:
    """#588 — `_global_scope_dirs` has a designed fallback for "cannot read
    the canonical list", but an EMPTY parse was returned instead of reaching
    it. Empty is the dangerous value: `_scope_targets` feeds both `git add`
    staging and the #361 ignore guard, so a `global` push staged nothing and
    the guard inspected nothing, with no error and no way to tell it apart
    from a vault that genuinely has no content.
    """

    @staticmethod
    def _with_packaged_default(monkeypatch, tmp_path, text):
        """Point git_ops at a stand-in packaged default.yaml.

        `_global_scope_dirs` resolves the file relative to its own module, so
        the stand-in is installed by patching that anchor rather than by
        writing over the real installed package.
        """
        from schist import git_ops

        stand_in = tmp_path / "pkg"
        stand_in.mkdir(exist_ok=True)
        (stand_in / "default.yaml").write_text(text, encoding="utf-8")
        monkeypatch.setattr(
            git_ops, "__file__", str(stand_in / "git_ops.py"))

    @pytest.mark.parametrize("text, why", [
        ("name: x\ndirectories: {}\n", "empty mapping — the old dict branch"),
        ("name: x\ndirectories: []\n", "empty list — the old list branch"),
        ("name: x\ndirectories:\n  bad: \"/\"\n",
         ('a value that rstrips to "" — became the pathspec "/", which git '
          'rejects as outside the repository')),
        ("name: x\n", "key absent entirely"),
        ("name: x\ndirectories: notes\n", "scalar, neither dict nor list"),
    ])
    def test_unusable_directories_falls_back_to_canonical_list(
            self, tmp_path, monkeypatch, text, why):
        from schist import git_ops

        self._with_packaged_default(monkeypatch, tmp_path, text)
        assert git_ops._global_scope_dirs() == git_ops.GLOBAL_SCOPE_FALLBACK_DIRS, why

    def test_a_real_declared_list_is_still_honored(self, tmp_path, monkeypatch):
        """The fallback must not swallow a usable answer."""
        from schist import git_ops

        self._with_packaged_default(
            monkeypatch, tmp_path, "directories:\n  a: lab/\n  b: notes/\n")
        assert git_ops._global_scope_dirs() == ["lab", "notes"]

    def test_empty_entries_are_dropped_but_real_ones_kept(
            self, tmp_path, monkeypatch):
        """A partially-mangled list keeps its usable entries rather than
        falling back wholesale — the fallback is for NO usable answer."""
        from schist import git_ops

        self._with_packaged_default(
            monkeypatch, tmp_path, 'directories:\n  a: "/"\n  b: notes/\n')
        assert git_ops._global_scope_dirs() == ["notes"]

    def test_staging_targets_are_nonempty_for_a_vault_with_content(
            self, tmp_path, monkeypatch):
        """The consequence the fix exists for: an unusable packaged default
        must not make `global` scope stage nothing."""
        from schist import git_ops

        self._with_packaged_default(
            monkeypatch, tmp_path, "name: x\ndirectories: {}\n")
        vault = tmp_path / "vault"
        (vault / "notes").mkdir(parents=True)
        (vault / "notes" / "a.md").write_text("x", encoding="utf-8")
        assert git_ops._scope_targets(str(vault), "global") == ["notes/"]


# ── #692: non-UTF-8 git output must not raise on the error paths ──────────

def _fake_git(tmp_path, monkeypatch, fail: str = ""):
    """A `git` whose every subcommand writes bytes that are not valid UTF-8 to
    both streams, succeeds, and — for the one named in `fail` — exits 1. The
    shape of a hub rejection echoing a latin-1 filename on a `remote:` line.
    Because the rest succeed, each call reaches every git invocation it makes,
    so every converted decode site is exercised, not just the first."""
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    git = bindir / "git"
    git.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        "  branch) echo main; exit 0;;\n"
        "  rev-list) echo 1; printf 'remote: caf\\351.md\\n' >&2; exit 0;;\n"
        "  rev-parse) echo 0123456789abcdef0123456789abcdef01234567;"
        " printf 'remote: caf\\351.md\\n' >&2; exit 0;;\n"
        "esac\n"
        "printf 'remote: caf\\351.md\\n'\n"
        "printf 'remote: caf\\351.md\\n' >&2\n"
        f'[ "$1" = "{fail}" ] && exit 1\n'
        "exit 0\n"
    )
    git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    vault = tmp_path / "vault"
    (vault / "research").mkdir(parents=True)
    return str(vault)


# (id, call, subcommand that fails, expected ok)
_NON_UTF8_CASES = [
    ("push", lambda v: git_ops.push(v), "push", False),
    ("fetch_origin", lambda v: git_ops.fetch_origin(v, "main"), "fetch", False),
    ("rebase_onto_fetched", lambda v: git_ops.rebase_onto_fetched(v), "rebase", False),
    ("commit_fails", lambda v: git_ops.commit(v, "m"), "commit", False),
    ("commit_ok_reads_head_sha", lambda v: git_ops.commit(v, "m"), "", True),
    ("stage_scope_files", lambda v: git_ops.stage_scope_files(v, "research"), "add", False),
    ("sparse_checkout_ok", lambda v: git_ops.setup_sparse_checkout(v, "research"), "", True),
    ("sparse_init_fails", lambda v: git_ops.setup_sparse_checkout(v, "research"), "sparse-checkout", False),
    ("sparse_checkout_fails", lambda v: git_ops.setup_sparse_checkout(v, "research"), "checkout", False),
    ("clone_shallow", lambda v: git_ops.clone_shallow("git@hub:v.git", v + "-c"), "clone", False),
]


@pytest.mark.parametrize("call,fail,expected", [c[1:] for c in _NON_UTF8_CASES],
                         ids=[c[0] for c in _NON_UTF8_CASES])
def test_non_utf8_git_output_returns_a_tuple_not_a_traceback(
        call, fail, expected, tmp_path, monkeypatch):
    vault = _fake_git(tmp_path, monkeypatch, fail)
    ok, _output = call(vault)
    assert ok is expected


def test_non_utf8_pull_abort_after_timeout_does_not_raise(tmp_path, monkeypatch):
    """The `rebase --abort` in the TimeoutExpired branch decodes too."""
    vault = _fake_git(tmp_path, monkeypatch, "rebase")
    real_run = subprocess.run

    def run(cmd, *a, **kw):
        if cmd[:2] == ["git", "rebase"] and "--abort" not in cmd:
            raise subprocess.TimeoutExpired(cmd, 60)
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(git_ops.subprocess, "run", run)
    ok, _output = git_ops.rebase_onto_fetched(vault)
    assert ok is False


def test_non_utf8_probes_answer_instead_of_raising(tmp_path, monkeypatch):
    vault = _fake_git(tmp_path, monkeypatch)
    assert git_ops.has_unpushed_commits(vault) is True
    assert git_ops.has_uncommitted_changes(vault) is True
    # the stub's ls-files lists a file, so every global dir counts as tracked
    assert git_ops._global_scope_targets(vault) == [f"{d}/" for d in git_ops._global_scope_dirs()]


def test_commit_stage_false_commits_only_what_is_already_staged(tmp_path):
    """#696: `stage=False` must run no `git add` at all — in particular not the
    `git add .` that an empty file list means — or an unstaged note rides into
    the commit."""
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "t@example.com"],
                 ["config", "user.name", "t"]):
        subprocess.run(["git", *args], cwd=repo, check=True)
    (repo / "seed.md").write_text("seed\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "seed"], cwd=repo, check=True)

    (repo / "staged.md").write_text("s\n")
    subprocess.run(["git", "add", "staged.md"], cwd=repo, check=True)
    (repo / "unstaged.md").write_text("u\n")
    (repo / "seed.md").unlink()
    subprocess.run(["git", "add", "-u"], cwd=repo, check=True)  # staged deletion

    ok, output = git_ops.commit(str(repo), "m", stage=False)

    assert ok, output
    tree = subprocess.run(["git", "ls-tree", "-r", "--name-only", "HEAD"], cwd=repo,
                          capture_output=True, text=True, check=True).stdout.split()
    assert tree == ["staged.md"]
    assert (repo / "unstaged.md").exists()


# ── #698 / #692: status --porcelain -z and the check-ignore round trip ────

def test_ignored_paths_from_porcelain_z_keeps_odd_names_and_skips_rename_sources():
    raw = (b"!! research/my notes.md~\0"
           b"R  research/new.md\0!! decoy\0"      # rename: the source token must be skipped
           b"!! research/caf\xe9~\0"
           b'!! research/a"b~\0')
    assert git_ops._ignored_paths_from_porcelain_z(raw) == [
        "research/my notes.md~",
        "research/caf\udce9~",
        'research/a"b~',
    ]


def test_confirmed_junk_sends_and_reads_undecodable_names_as_bytes(tmp_path, monkeypatch):
    """check-ignore gets the name as the bytes it came from; a text-mode stdin
    would raise UnicodeEncodeError on the surrogate."""
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    git = bindir / "git"
    git.write_text("#!/bin/sh\ncat >/dev/null\nprintf 'ig\\0 1\\0*~\\0research/caf\\351~\\0'\n")
    git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    name = "research/caf\udce9~"
    assert git_ops._confirmed_junk(str(tmp_path), [name]) == {name}


@pytest.mark.parametrize("raw,expected", [
    (b"R  research/new.md\0!! decoy\0!! research/a~\0", ["research/a~"]),   # index rename, column X
    (b" R research/new.md\0!! decoy\0!! research/a~\0", ["research/a~"]),   # intent-to-add rename, column Y
    (b"C  research/new.md\0!! decoy\0!! research/a~\0", ["research/a~"]),   # copy
], ids=["rename-X", "rename-Y", "copy"])
def test_porcelain_z_skips_the_source_token_of_every_rename_and_copy_shape(raw, expected):
    assert git_ops._ignored_paths_from_porcelain_z(raw) == expected


def test_a_blocking_name_with_a_newline_or_escape_is_one_printable_line(tmp_path):
    """-z drops the escaping git's quoting used to give; the message must not
    be split by a newline or carry a raw ESC."""
    vault = tmp_path / "v"
    vault.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=vault, check=True)
    (vault / "research").mkdir()
    (vault / ".gitignore").write_text("*secret*\n")
    (vault / "research" / "a\nsecret\x1b[31m.md").write_text("x\n")
    ok, msg = git_ops.stage_scope_files(str(vault), "research")
    assert ok is False
    assert "\x1b" not in msg
    assert "a\\x0asecret\\x1b[31m.md" in msg
    assert "research/a\nsecret" not in msg


# ── #692: ref and path names that are not valid UTF-8 ────────────────────

def _fake_git_printing(tmp_path, monkeypatch, body: str):
    bindir = tmp_path / "fakebin"
    bindir.mkdir(exist_ok=True)
    git = bindir / "git"
    git.write_text("#!/bin/sh\n" + body + "\n")
    git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")


def test_current_branch_keeps_a_non_utf8_name_so_it_can_go_back_to_git(tmp_path, monkeypatch):
    """The name is handed straight back to `git pull origin <branch>`, so it must
    survive the round trip byte for byte (surrogateescape), not raise and not
    be replaced."""
    _fake_git_printing(tmp_path, monkeypatch, "printf 'caf\\351\\n'")
    name = git_ops.current_branch(str(tmp_path))
    assert os.fsencode(name) == b"caf\xe9"


class TestGlobalScopeReadsVaultConfig:
    """#734 — `global` scope took its directory list from the packaged
    default.yaml only, so a directory the vault's own schist.yaml adds (a
    `tools/` axis) was never staged: `sync push` said "Nothing to push" and
    `paths_outside_scope` refused the path the hub ACL allows."""

    @staticmethod
    def _vault(tmp_path, schist_yaml=None):
        vault = tmp_path / "vault"
        vault.mkdir()
        if schist_yaml is not None:
            (vault / "schist.yaml").write_text(schist_yaml, encoding="utf-8")
        return str(vault)

    def test_vault_directories_list_decides(self, tmp_path):
        from schist import git_ops

        vault = self._vault(tmp_path, "directories:\n  - notes\n  - tools/\n")
        assert git_ops._global_scope_dirs(vault) == ["notes", "tools"]
        assert git_ops.scope_dirs("global", vault) == ["notes", "tools"]

    @pytest.mark.parametrize("text, why", [
        (None, "no schist.yaml"),
        ("name: x\n", "no directories key"),
        ("directories:\n  a: notes\n", "a mapping, which only default.yaml uses"),
        ("directories: []\n", "an empty list must not make global stage nothing"),
        ("directories: [\n", "unparseable YAML"),
        ("- notes\n", "top level is not a mapping"),
        ('directories: [".", "..", "/etc", ".schist", "../x", ""]\n',
         "every entry unsafe as a pathspec"),
        ('directories: [":", ":/", ":!notes", "*", "n?tes", "[a]", "a\\\\b"]\n',
         "every entry carries pathspec magic or a glob character"),
    ])
    def test_unusable_vault_config_falls_back_to_packaged(self, tmp_path, text, why):
        from schist import git_ops

        vault = self._vault(tmp_path, text)
        assert git_ops._global_scope_dirs(vault) == git_ops._global_scope_dirs(), why

    def test_unsafe_entries_dropped_and_duplicates_merged(self, tmp_path):
        from schist import git_ops

        vault = self._vault(
            tmp_path, 'directories: [notes, ".", "/abs", .git, tools, "tools/", ":"]\n')
        assert git_ops._global_scope_dirs(vault) == ["notes", "tools"]

    def test_nested_entry_counts_by_its_first_segment(self, tmp_path):
        """Ingest indexes all of `research/` for a `research/ai` entry
        (first path segment), so `global` must stage all of it too."""
        from schist import git_ops

        vault = self._vault(tmp_path, "directories: [research/ai, ./notes, research]\n")
        assert git_ops._global_scope_dirs(vault) == ["research", "notes"]
        assert git_ops.paths_outside_scope(
            vault, "global", ["research/x.md", "research/ai/y.md"]) == []

    @staticmethod
    def _git_env():
        return {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}

    def _commit_all(self, vault):
        for cmd in (["git", "init", "-q", "-b", "main"], ["git", "add", "-A"],
                    ["git", "commit", "-q", "-m", "init"]):
            subprocess.run(cmd, cwd=vault, check=True, env=self._git_env())

    @staticmethod
    def _staged(vault):
        return subprocess.run(
            ["git", "diff", "--cached", "--name-only"], cwd=vault,
            capture_output=True, text=True, check=True).stdout.split()

    def test_magic_entry_does_not_stage_the_whole_vault(self, tmp_path):
        """A `:` entry became the pathspec `:/`, which is the whole tree:
        vault.yaml and a file in an undeclared directory were staged."""
        from schist import git_ops

        vault = self._vault(tmp_path, 'directories: [notes, ":"]\n')
        v = Path(vault)
        for rel in ("notes/x.md", "shared/s.md", "vault.yaml"):
            (v / rel).parent.mkdir(exist_ok=True)
            (v / rel).write_text("one\n", encoding="utf-8")
        self._commit_all(vault)
        for rel in ("notes/x.md", "shared/s.md", "vault.yaml"):
            (v / rel).write_text("two\n", encoding="utf-8")

        ok, msg = git_ops.stage_scope_files(vault, "global")
        assert ok, msg
        assert self._staged(vault) == ["notes/x.md"]

    def test_sparse_spoke_skips_a_vault_dir_outside_its_cone(self, tmp_path):
        """A spoke whose cone predates a directory the vault's schist.yaml
        lists: `git add -- tools/` exits 1 on the tracked, not-checked-out
        files, which failed every push. The directory is skipped with a
        warning naming the command that checks it out."""
        from schist import git_ops

        src = Path(self._vault(tmp_path, "directories: [notes, tools]\n"))
        for d in ("notes", "tools"):
            (src / d).mkdir()
            (src / d / "x.md").write_text("one\n", encoding="utf-8")
        self._commit_all(str(src))
        spoke = tmp_path / "spoke"
        env = self._git_env()
        subprocess.run(["git", "clone", "-q", "--no-checkout", f"file://{src}", str(spoke)],
                       check=True, env=env)
        for cmd in (["git", "sparse-checkout", "init", "--cone"],
                    ["git", "sparse-checkout", "set", "notes"], ["git", "checkout", "-q"]):
            subprocess.run(cmd, cwd=spoke, check=True, env=env)
        assert not (spoke / "tools").exists()
        (spoke / "notes" / "x.md").write_text("two\n", encoding="utf-8")

        ok, msg = git_ops.stage_scope_files(str(spoke), "global")
        assert ok, msg
        assert self._staged(str(spoke)) == ["notes/x.md"]
        assert msg.startswith(git_ops.SPARSE_SKIP_WARNING_PREFIX)
        assert "tools/" in msg and "`git sparse-checkout add tools`" in msg

        # Once checked out, the directory is staged with no warning.
        subprocess.run(["git", "sparse-checkout", "add", "tools"], cwd=spoke,
                       check=True, env=env)
        (spoke / "tools" / "x.md").write_text("two\n", encoding="utf-8")
        ok, msg = git_ops.stage_scope_files(str(spoke), "global")
        assert ok, msg
        assert msg == ""
        assert self._staged(str(spoke)) == ["notes/x.md", "tools/x.md"]

    def test_parity_corpus(self):
        """schema/global-scope-dirs-parity.json is shared with the MCP
        server's scopeDirsFromConfig (mcp-server/tests/global-scope-dirs-parity.test.ts)."""
        import json
        from schist import git_ops

        corpus = Path(__file__).resolve().parents[2] / "schema" / "global-scope-dirs-parity.json"
        cases = json.loads(corpus.read_text(encoding="utf-8"))
        assert len(cases) >= 10
        for c in cases:
            assert git_ops.scope_dirs_from_config(c["config"]) == c["dirs"], c["name"]

    def test_paths_outside_scope_uses_vault_directories(self, tmp_path):
        from schist import git_ops

        vault = self._vault(tmp_path, "directories: [notes, tools]\n")
        assert git_ops.paths_outside_scope(
            vault, "global", ["tools/a.md", "notes/b.md", "vault.yaml"]) == ["vault.yaml"]

    def test_sync_push_stages_an_edit_in_a_vault_added_directory(self, tmp_path):
        """The reported symptom, end to end against real git: an edit under a
        directory only the vault configures is staged by a `global` push."""
        from schist import git_ops

        vault = self._vault(tmp_path, "directories: [notes, tools]\n")
        for d in ("notes", "tools"):
            (Path(vault) / d).mkdir()
            (Path(vault) / d / "x.md").write_text("one\n", encoding="utf-8")
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        for cmd in (["git", "init", "-q", "-b", "main"], ["git", "add", "-A"],
                    ["git", "commit", "-q", "-m", "init"]):
            subprocess.run(cmd, cwd=vault, check=True, env=env)
        (Path(vault) / "tools" / "x.md").write_text("two\n", encoding="utf-8")

        ok, msg = git_ops.stage_scope_files(vault, "global")
        assert ok, msg
        staged = subprocess.run(
            ["git", "diff", "--cached", "--name-only"], cwd=vault,
            capture_output=True, text=True, check=True).stdout.split()
        assert staged == ["tools/x.md"]


def test_named_commit_preserves_partially_staged_neighbor(tmp_path):
    _init_repo(tmp_path)
    literal = "note[1].md"
    neighbor = "note1.md"
    (tmp_path / literal).write_text("owned")
    (tmp_path / neighbor).write_text("staged")
    subprocess.run(["git", "add", "--", neighbor], cwd=tmp_path, check=True)
    (tmp_path / neighbor).write_text("working")
    _write_hook(tmp_path, "pre-commit", 'git diff --cached --name-only > .git/hook-paths\n')
    ok, detail = git_ops.commit(str(tmp_path), "owned", [literal])
    assert ok, detail
    assert (tmp_path / ".git/hook-paths").read_text().splitlines() == [literal]

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path)
    assert git("diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").splitlines() == [literal.encode()]
    assert git("show", ":" + neighbor) == b"staged"
    assert (tmp_path / neighbor).read_bytes() == b"working"


@pytest.mark.parametrize("state", ["staged", "unstaged", "partial", "assume-unchanged", "skip-worktree"])
def test_owned_path_refuses_hand_edit(tmp_path, state):
    from argparse import Namespace
    from schist.commands import link

    _init_repo(tmp_path)
    note = tmp_path / "note.md"
    note.write_text("base")
    _commit_all(tmp_path, "seed note")
    flagged = state in ("assume-unchanged", "skip-worktree")
    if flagged:
        subprocess.run(["git", "update-index", "--" + state, note.name], cwd=tmp_path, check=True)
    note.write_text("hand edit")
    if state in ("staged", "partial"):
        subprocess.run(["git", "add", "note.md"], cwd=tmp_path, check=True)
    if state == "partial":
        note.write_text("later bytes")
    head = _head(tmp_path)
    staged = subprocess.check_output(["git", "show", ":" + note.name], cwd=tmp_path)
    disk = note.read_bytes()
    args = Namespace(source=note.name, target="other.md", link_type="extends", context=None)
    with pytest.raises(SystemExit, match="skip-worktree" if flagged else "set aside edits"):
        link(args, str(tmp_path), str(tmp_path / ".schist" / "index.db"))
    assert _head(tmp_path) == head
    assert subprocess.check_output(["git", "show", ":" + note.name], cwd=tmp_path) == staged
    assert note.read_bytes() == disk

def test_write_path_probe_reports_timeout(tmp_path, monkeypatch):
    def stall(*args, **kwargs):
        raise subprocess.TimeoutExpired("git", 60)

    monkeypatch.setattr(subprocess, "run", stall)
    with pytest.raises(SystemExit, match="could not check changes to note.md"):
        git_ops.require_clean_write_path(str(tmp_path), "note.md")


def test_uncommitted_markdown_reports_a_rename_by_its_destination_only(tmp_path):
    repo = tmp_path / "v"
    repo.mkdir()
    _init_repo(repo)
    (repo / "old.md").write_text("one\ntwo\nthree\nfour\n")
    subprocess.run(["git", "add", "old.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "seed"], cwd=repo, check=True)
    subprocess.run(["git", "mv", "old.md", "new.md"], cwd=repo, check=True)
    (repo / "other.md").write_text("x\n")

    assert sorted(git_ops.uncommitted_markdown(str(repo))) == ["new.md", "other.md"]
