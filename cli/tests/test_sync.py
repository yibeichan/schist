# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for spoke sync operations: init, pull, push."""

from __future__ import annotations

import json
import os
import subprocess
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from schist import git_ops as git_ops_mod
from schist.spoke_config import SpokeConfig, save_spoke_config


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_spoke(tmp_path: Path, scope: str = "research/mario") -> str:
    """Create a minimal spoke vault directory with config."""
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / ".git").mkdir()
    (vault / scope).mkdir(parents=True)
    save_spoke_config(str(vault), SpokeConfig(
        hub="git@pi.local:vault.git",
        identity="cluster-mario",
        scope=scope,
    ))
    return str(vault)


def test_atomic_hook_write_cleans_temp_on_rename_failure(tmp_path, monkeypatch):
    """#442: a failed hook install leaves the old executable and no temp."""
    import schist.sync as sync

    hook = tmp_path / "pre-commit"
    hook.write_text("old hook\n", encoding="utf-8")

    def boom(_src, _dst):
        raise OSError("simulated rename failure")

    monkeypatch.setattr(sync.os, "replace", boom)
    with pytest.raises(OSError, match="simulated rename failure"):
        sync._atomic_write_hook(hook, "new hook\n")

    assert hook.read_text(encoding="utf-8") == "old hook\n"
    assert [p.name for p in tmp_path.iterdir()] == ["pre-commit"]


def test_atomic_hook_write_uses_unique_executable_temps(tmp_path, monkeypatch):
    """#442: concurrent installs cannot race over one fixed .tmp path."""
    import schist.sync as sync

    hook = tmp_path / "post-commit"
    sources = []
    real_replace = sync.os.replace

    def record_replace(src, dst):
        sources.append(Path(src))
        return real_replace(src, dst)

    monkeypatch.setattr(sync.os, "replace", record_replace)
    sync._atomic_write_hook(hook, "#!/bin/sh\nexit 0\n")
    sync._atomic_write_hook(hook, "#!/bin/sh\nexit 1\n")

    assert len(set(sources)) == 2
    assert all(src.parent == tmp_path for src in sources)
    assert hook.read_text(encoding="utf-8") == "#!/bin/sh\nexit 1\n"
    assert hook.stat().st_mode & 0o111 == 0o111


@pytest.mark.parametrize("sentinel,force", [
    ("rebase-merge", False),
    ("MERGE_HEAD", False),
    ("index.lock", False),
    ("index.lock", True),
])
def test_cleanup_stale_state_in_separate_git_dir(
    tmp_path, capsys, sentinel, force,
):
    """Gitfile vaults must inspect the gitdir that Git actually uses (#649)."""
    from schist.sync import cleanup_stale_git_state

    vault = tmp_path / "vault"
    git_dir = tmp_path / "separate-git-dir"
    subprocess.run(
        ["git", "init", "--separate-git-dir", str(git_dir), str(vault)],
        check=True, capture_output=True,
    )
    assert (vault / ".git").is_file()
    marker = git_dir / sentinel
    if sentinel == "rebase-merge":
        marker.mkdir()
    else:
        marker.write_text("held\n")

    with patch("schist.sync._cleanup_rebase_state") as abort_rebase:
        if sentinel in ("MERGE_HEAD", "index.lock") and not force:
            with pytest.raises(SystemExit):
                cleanup_stale_git_state(str(vault), force=force)
            expected = "merge in progress" if sentinel == "MERGE_HEAD" else "index.lock"
            assert expected in capsys.readouterr().err
        else:
            cleanup_stale_git_state(str(vault), force=force)
        if sentinel == "rebase-merge":
            abort_rebase.assert_called_once_with(str(vault))
        elif force:
            assert not marker.exists()


def _separate_git_dir_vault(tmp_path: Path) -> tuple[Path, Path]:
    vault = tmp_path / "vault"
    git_dir = tmp_path / "separate-git-dir"
    subprocess.run(
        ["git", "init", "-q", "--separate-git-dir", str(git_dir), str(vault)],
        check=True, capture_output=True,
    )
    assert (vault / ".git").is_file()
    return vault, git_dir


def _rebase_cleanup_always_fails(real, rev_parse_fails: bool = False, rev_parse_raises: bool = False):
    """Fail `rebase --abort/--quit` so the manual-fix message is reached."""
    def fake(vault_path, args):
        if args and args[0] == "rebase":
            return subprocess.CompletedProcess(args, 1, "", "rebase: boom")
        if rev_parse_raises and args[:1] == ["rev-parse"]:
            raise FileNotFoundError("git")
        if rev_parse_fails and args[:1] == ["rev-parse"]:
            return subprocess.CompletedProcess(args, 128, "", "fatal: not a git repo")
        return real(vault_path, args)
    return fake


def test_rebase_cleanup_manual_fix_names_the_real_git_dir(tmp_path, capsys, monkeypatch):
    """#671: the sentinels live in the resolved git dir of a gitfile vault,
    not under `<vault>/.git/`, which is a file there."""
    import schist.sync as sync

    vault, git_dir = _separate_git_dir_vault(tmp_path)
    monkeypatch.setattr(sync, "_run_git_cleanup", _rebase_cleanup_always_fails(sync._run_git_cleanup))
    with pytest.raises(SystemExit):
        sync._cleanup_rebase_state(str(vault))
    err = capsys.readouterr().err
    real = git_dir.resolve()
    assert f"{real}/rebase-merge" in err
    assert f"{real}/rebase-apply" in err
    assert ".git/rebase" not in err


def test_rebase_cleanup_manual_fix_does_not_guess_a_path_when_git_cannot_say(
    tmp_path, capsys, monkeypatch,
):
    """#671: if the git dir cannot be resolved, say how to find it instead of
    naming a path that may not exist."""
    import schist.sync as sync

    vault, _ = _separate_git_dir_vault(tmp_path)
    monkeypatch.setattr(
        sync, "_run_git_cleanup",
        _rebase_cleanup_always_fails(sync._run_git_cleanup, rev_parse_fails=True),
    )
    with pytest.raises(SystemExit):
        sync._cleanup_rebase_state(str(vault))
    err = capsys.readouterr().err
    assert "--absolute-git-dir" in err
    assert ".git/rebase" not in err


def test_rebase_cleanup_manual_fix_survives_an_oserror_resolving_the_git_dir(
    tmp_path, capsys, monkeypatch,
):
    """The hint runs on the way to sys.exit(1): an OSError there must not turn
    the clean exit into a traceback."""
    import schist.sync as sync

    vault, _ = _separate_git_dir_vault(tmp_path)
    monkeypatch.setattr(
        sync, "_run_git_cleanup",
        _rebase_cleanup_always_fails(sync._run_git_cleanup, rev_parse_raises=True),
    )
    with pytest.raises(SystemExit):
        sync._cleanup_rebase_state(str(vault))
    assert "--absolute-git-dir" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# init_spoke
# ---------------------------------------------------------------------------


class TestInitSpoke:
    def test_rejects_missing_hub(self, tmp_path, capsys):
        from schist.sync import init_spoke

        args = MagicMock(hub=None, scope="research/mario", identity="cluster-mario")
        with pytest.raises(SystemExit):
            init_spoke(args, str(tmp_path / "new"), "db.sqlite")
        assert "--hub is required" in capsys.readouterr().err

    def test_rejects_missing_scope(self, tmp_path, capsys):
        from schist.sync import init_spoke

        args = MagicMock(hub="git@host:repo.git", scope=None, identity="cluster-mario")
        with pytest.raises(SystemExit):
            init_spoke(args, str(tmp_path / "new"), "db.sqlite")
        assert "--scope is required" in capsys.readouterr().err

    def test_rejects_missing_identity(self, tmp_path, capsys):
        from schist.sync import init_spoke

        args = MagicMock(hub="git@host:repo.git", scope="research/mario", identity=None)
        with pytest.raises(SystemExit):
            init_spoke(args, str(tmp_path / "new"), "db.sqlite")
        assert "--identity is required" in capsys.readouterr().err

    def test_rejects_nonempty_dir(self, tmp_path, capsys):
        from schist.sync import init_spoke

        dest = tmp_path / "existing"
        dest.mkdir()
        (dest / "file.txt").write_text("content")
        args = MagicMock(hub="git@host:repo.git", scope="s", identity="id")
        with pytest.raises(SystemExit):
            init_spoke(args, str(dest), "db.sqlite")
        assert "already exists" in capsys.readouterr().err

    @patch("schist.sync.git_ops.clone_shallow", return_value=(True, ""))
    @patch("schist.sync.git_ops.setup_sparse_checkout", return_value=(True, ""))
    @patch("schist.sync._rebuild_index")
    def test_creates_spoke_config(self, mock_ingest, mock_sparse, mock_clone, tmp_path, capsys):
        from schist.spoke_config import is_spoke, load_spoke_config
        from schist.sync import init_spoke

        dest = str(tmp_path / "spoke")
        args = MagicMock(hub="git@pi:vault.git", scope="research/mario", identity="cluster-mario")

        # clone_shallow now receives the staging path (not `dest`); create
        # whatever path the caller passes so the mock works regardless.
        def create_at_arg(hub_url, dest_path, *a, **kw):
            Path(dest_path).mkdir(parents=True, exist_ok=True)
            (Path(dest_path) / ".git" / "info").mkdir(parents=True)
            return True, ""
        mock_clone.side_effect = create_at_arg

        init_spoke(args, dest, str(tmp_path / "db.sqlite"))

        assert is_spoke(dest)
        config = load_spoke_config(dest)
        assert config.hub == "git@pi:vault.git"
        assert config.identity == "cluster-mario"
        assert config.scope == "research/mario"

        # Verify exclude file
        exclude = Path(dest) / ".git" / "info" / "exclude"
        assert "spoke.yaml" in exclude.read_text()

        output = capsys.readouterr().out
        assert "Spoke initialized" in output

    @patch("schist.sync.git_ops.clone_shallow", return_value=(False, "Connection refused"))
    def test_clone_failure_cleans_up(self, mock_clone, tmp_path, capsys):
        from schist.sync import init_spoke

        dest = tmp_path / "spoke"
        args = MagicMock(hub="git@bad:repo.git", scope="s", identity="id")
        with pytest.raises(SystemExit):
            init_spoke(args, str(dest), "db.sqlite")
        assert not dest.exists()
        assert "clone failed" in capsys.readouterr().err

    @patch("schist.sync.git_ops.clone_shallow")
    @patch("schist.sync.git_ops.setup_sparse_checkout",
           return_value=(False, "scope path produces empty checkout"))
    def test_sparse_checkout_failure_leaves_no_target_dir(
        self, mock_sparse, mock_clone, tmp_path, capsys
    ):
        """Issue #41: failure mid-init must leave the target dir absent so
        the user can re-run init without `rm -rf`."""
        from schist.sync import init_spoke

        dest = tmp_path / "spoke"

        # clone_shallow gets called with the staging path, not `dest`.
        # Create whatever directory the function asks for, return success.
        def create_at_arg(hub_url, dest_path, *a, **kw):
            Path(dest_path).mkdir(parents=True, exist_ok=True)
            (Path(dest_path) / ".git" / "info").mkdir(parents=True)
            return True, ""
        mock_clone.side_effect = create_at_arg

        args = MagicMock(
            hub="git@pi:vault.git", scope="bad/scope", identity="cluster",
        )
        with pytest.raises(SystemExit):
            init_spoke(args, str(dest), str(tmp_path / "db.sqlite"))

        # Target dir absent (or empty) — user can re-run.
        assert not dest.exists() or not any(dest.iterdir())

        # No leftover staging dir in the parent.
        leftovers = [
            p for p in tmp_path.iterdir()
            if p.name.startswith(".spoke.init-")
        ]
        assert leftovers == [], f"staging leftovers: {leftovers}"

        assert "sparse checkout failed" in capsys.readouterr().err

    @patch("schist.sync.git_ops.clone_shallow")
    @patch("schist.sync.git_ops.setup_sparse_checkout", return_value=(True, ""))
    @patch("schist.sync._install_local_hooks", side_effect=OSError("disk full"))
    def test_hook_install_failure_leaves_no_target_dir(
        self, mock_hooks, mock_sparse, mock_clone, tmp_path, capsys
    ):
        """Failure in a step that today has NO cleanup (hooks install) must
        also leave the target dir absent under the staging refactor."""
        from schist.sync import init_spoke

        dest = tmp_path / "spoke"

        def create_at_arg(hub_url, dest_path, *a, **kw):
            Path(dest_path).mkdir(parents=True, exist_ok=True)
            (Path(dest_path) / ".git" / "info").mkdir(parents=True)
            return True, ""
        mock_clone.side_effect = create_at_arg

        args = MagicMock(
            hub="git@pi:vault.git", scope="research/x", identity="cluster",
        )
        with pytest.raises(SystemExit):
            init_spoke(args, str(dest), str(tmp_path / "db.sqlite"))

        assert not dest.exists() or not any(dest.iterdir())
        leftovers = [
            p for p in tmp_path.iterdir()
            if p.name.startswith(".spoke.init-")
        ]
        assert leftovers == []

    @patch("schist.sync.git_ops.clone_shallow")
    @patch("schist.sync.git_ops.setup_sparse_checkout", return_value=(True, ""))
    @patch("schist.sync._install_local_hooks", side_effect=OSError("disk full"))
    @patch("schist.sync.shutil.rmtree", side_effect=OSError("rmtree denied"))
    def test_cleanup_failure_surfaces_manual_fix_hint(
        self, mock_rmtree, mock_hooks, mock_sparse, mock_clone, tmp_path, capsys
    ):
        """When BOTH the build and the cleanup fail, surface a 'Manual fix:
        rm -rf <path>' hint so the user can recover."""
        from schist.sync import init_spoke

        dest = tmp_path / "spoke"

        def create_at_arg(hub_url, dest_path, *a, **kw):
            Path(dest_path).mkdir(parents=True, exist_ok=True)
            (Path(dest_path) / ".git" / "info").mkdir(parents=True)
            return True, ""
        mock_clone.side_effect = create_at_arg

        args = MagicMock(
            hub="git@pi:vault.git", scope="research/x", identity="cluster",
        )
        with pytest.raises(SystemExit):
            init_spoke(args, str(dest), str(tmp_path / "db.sqlite"))

        err = capsys.readouterr().err
        assert "disk full" in err  # original error preserved
        assert "Manual fix: rm -rf" in err  # cleanup-failure hint

    def test_final_install_race_cleans_staging(self, tmp_path, monkeypatch, capsys):
        """If the target becomes non-empty after the pre-check, init_spoke
        should clean staging and report a user-facing install error."""
        from schist import sync as sync_mod

        dest = tmp_path / "spoke"

        def fake_build(staging, hub, scope, identity):
            staging.mkdir(parents=True)
            (staging / ".git" / "info").mkdir(parents=True)
            dest.mkdir()
            (dest / "intruder").write_text("raced\n")

        monkeypatch.setattr(sync_mod, "_build_spoke_in_staging", fake_build)

        args = MagicMock(hub="git@pi:vault.git", scope="research/x", identity="cluster")
        with pytest.raises(SystemExit):
            sync_mod.init_spoke(args, str(dest), str(tmp_path / "db.sqlite"))

        err = capsys.readouterr().err
        assert "failed to install vault" in err
        assert not list(tmp_path.glob(".spoke.init-*"))
        assert (dest / "intruder").read_text() == "raced\n"

    @patch("schist.sync.git_ops.clone_shallow", return_value=(True, ""))
    @patch("schist.sync.git_ops.setup_sparse_checkout", return_value=(True, ""))
    @patch("schist.sync._rebuild_index")
    def test_installs_local_hooks(self, mock_ingest, mock_sparse, mock_clone, tmp_path):
        """Spoke init must install the post-commit + pre-commit hooks so the
        spoke behaves like a standalone vault for local commits — without
        them, post-commit ingest never fires and staged secrets aren't blocked.
        """
        from schist.sync import init_spoke

        dest = str(tmp_path / "spoke")

        # clone_shallow now receives the staging path (not `dest`); create
        # whatever path the caller passes so the mock works regardless.
        def create_at_arg(hub_url, dest_path, *a, **kw):
            Path(dest_path).mkdir(parents=True, exist_ok=True)
            (Path(dest_path) / ".git" / "info").mkdir(parents=True)
            return True, ""
        mock_clone.side_effect = create_at_arg

        args = MagicMock(hub="git@pi:vault.git", scope="research/x", identity="x")
        init_spoke(args, dest, str(tmp_path / "db.sqlite"))

        post = Path(dest) / ".git" / "hooks" / "post-commit"
        pre = Path(dest) / ".git" / "hooks" / "pre-commit"
        assert post.is_file() and "schist post-commit" in post.read_text()
        assert pre.is_file() and "schist pre-commit" in pre.read_text()
        # Hooks must be executable for git to invoke them.
        assert post.stat().st_mode & 0o111
        assert pre.stat().st_mode & 0o111


# ---------------------------------------------------------------------------
# sync_pull
# ---------------------------------------------------------------------------


class TestSyncPull:
    def test_non_spoke_fails(self, tmp_path, capsys):
        from schist.sync import sync_pull

        vault = tmp_path / "vault"
        vault.mkdir()
        args = MagicMock()
        with pytest.raises(SystemExit):
            sync_pull(args, str(vault), "db.sqlite")
        assert "not a spoke vault" in capsys.readouterr().err

    @patch("schist.sync.git_ops.rebase_onto_fetched", return_value=(True, "Already up to date."))
    @patch("schist.sync._rebuild_index")
    def test_pull_rebuilds_db(self, mock_ingest, mock_pull, tmp_path, capsys):
        from schist.sync import sync_pull

        vault = _make_spoke(tmp_path)
        db = Path(vault) / ".schist" / "schist.db"
        db.parent.mkdir(parents=True, exist_ok=True)
        db.write_text("old data")

        args = MagicMock()
        sync_pull(args, vault, str(db))

        # DB should have been deleted before rebuild
        mock_ingest.assert_called_once()
        assert "Pull complete" in capsys.readouterr().out

    @patch("schist.sync.git_ops.rebase_onto_fetched", return_value=(True, ""))
    @patch("schist.sync._rebuild_index")
    @patch("subprocess.run")
    def test_pull_heals_leftover_rebase(self, mock_run, mock_ingest, mock_pull, tmp_path, capsys):
        """sync_pull aborts a prior half-rebase (e.g. from a SIGKILL'd MCP pull)."""
        from schist.sync import sync_pull

        vault = _make_spoke(tmp_path)
        # Simulate a leftover rebase directory from a killed pull
        (Path(vault) / ".git" / "rebase-merge").mkdir(parents=True)

        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

        args = MagicMock()
        sync_pull(args, vault, "db.sqlite")

        # subprocess.run should have been called with git rebase --abort
        called_with_abort = any(
            ("rebase" in (call.args[0] if call.args else []) and
             "--abort" in (call.args[0] if call.args else []))
            for call in mock_run.call_args_list
        )
        assert called_with_abort, f"expected rebase --abort, got calls: {mock_run.call_args_list}"
        assert "Aborting leftover rebase" in capsys.readouterr().err

    @patch("schist.sync.git_ops.rebase_onto_fetched", return_value=(True, ""))
    @patch("schist.sync._rebuild_index")
    @patch("subprocess.run")
    def test_pull_falls_back_to_rebase_quit(self, mock_run, mock_ingest, mock_pull, tmp_path, capsys):
        """If `rebase --abort` fails, sync_pull tries `rebase --quit` as fallback."""
        from schist.sync import sync_pull

        vault = _make_spoke(tmp_path)
        (Path(vault) / ".git" / "rebase-apply").mkdir(parents=True)

        # rebase --abort fails; rebase --quit succeeds. The refs/stash probes
        # around --quit (autostash recovery) answer "no stash".
        def _run(argv, *a, **kw):
            if argv[1:3] == ["rebase", "--abort"]:
                return MagicMock(returncode=128, stdout="", stderr="fatal: no rebase in progress")
            if argv[1] == "rev-parse":
                return MagicMock(returncode=1, stdout="", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")
        mock_run.side_effect = _run

        args = MagicMock()
        sync_pull(args, vault, "db.sqlite")  # should not sys.exit

        calls = [call.args[0] for call in mock_run.call_args_list if call.args]
        assert ["git", "rebase", "--abort"] in calls
        assert ["git", "rebase", "--quit"] in calls

    @patch("schist.sync._rebuild_index")
    @patch("subprocess.run")
    def test_pull_exits_when_rebase_cleanup_fails(self, mock_run, mock_ingest, tmp_path, capsys):
        """If both --abort and --quit fail, sync_pull exits with a clear error."""
        from schist.sync import sync_pull

        vault = _make_spoke(tmp_path)
        (Path(vault) / ".git" / "rebase-merge").mkdir(parents=True)

        # Both abort and quit fail
        mock_run.return_value = MagicMock(returncode=128, stdout="", stderr="git is confused")

        args = MagicMock()
        with pytest.raises(SystemExit):
            sync_pull(args, vault, "db.sqlite")

        err = capsys.readouterr().err
        assert "could not clear rebase state" in err
        assert "Manual fix" in err

    @patch(
        "schist.sync.git_ops.rebase_onto_fetched",
        return_value=(
            False,
            "Auto-merging research/mario/a.md\n"
            "CONFLICT (content): Merge conflict in research/mario/a.md\n"
            "Auto-merging research/mario/b.md\n"
            "CONFLICT (content): Merge conflict in research/mario/b.md\n"
            "error: Failed to merge in the changes.",
        ),
    )
    def test_pull_conflict_rich_recovery_message(self, mock_pull, tmp_path, capsys):
        """On conflict, sync_pull prints conflicting-file list + 3 recovery
        paths (INSPECT, MANUAL REBASE, RE-CLONE) and explicitly tells the
        user their local state is unchanged."""
        from schist.sync import sync_pull

        vault = _make_spoke(tmp_path)
        args = MagicMock()
        with pytest.raises(SystemExit):
            sync_pull(args, vault, "db.sqlite")
        err = capsys.readouterr().err

        # Core message: what happened + that local state is safe
        assert "pull failed with conflicts" in err
        assert "Local state is unchanged" in err
        assert "auto-aborted" in err

        # Both conflicting files appear in the list
        assert "research/mario/a.md" in err
        assert "research/mario/b.md" in err

        # All three recovery paths are presented
        assert "INSPECT" in err
        assert "MANUAL REBASE" in err
        assert "RE-CLONE" in err

        # Re-clone option shows the exact re-init command with spoke identity
        assert "schist init --spoke" in err
        assert "cluster-mario" in err  # identity from _make_spoke()
        assert "git@pi.local:vault.git" in err  # hub URL from _make_spoke()

    def test_pull_network_error_says_unreachable_and_keeps_detail(self, tmp_path, capsys):
        """A transport failure is "the hub never answered", not "pull failed".

        Behaviour change in #567: this case used to print the generic
        `Error: pull failed — <raw>`, which gave every downstream consumer
        nothing to classify on. The launchd daily-health job guessed from that
        string and defaulted to "probably a rebase conflict", writing a
        write-blocking sentinel for a dead VPN. The raw output is still
        carried — on the Detail line — so nothing is lost.
        """
        from schist.sync import sync_pull

        vault = _make_spoke(tmp_path)
        args = MagicMock()
        with patch(
            "schist.sync.git_ops.rebase_onto_fetched",
            return_value=(False, "fatal: Could not resolve hostname pi.local"),
        ), pytest.raises(SystemExit):
            sync_pull(args, vault, "db.sqlite")
        err = capsys.readouterr().err
        assert "Hub unreachable" in err
        assert "Could not resolve hostname" in err
        # None of the rich-recovery headers should appear
        assert "INSPECT" not in err
        assert "RE-CLONE" not in err

    def test_pull_unclassified_error_keeps_raw_output(self, tmp_path, capsys):
        """Neither a conflict nor a transport failure: still the generic
        message, still the raw output, still no recovery block. Pins that the
        new network branch did not swallow the fallback."""
        from schist.sync import sync_pull

        vault = _make_spoke(tmp_path)
        args = MagicMock()
        with patch(
            "schist.sync.git_ops.rebase_onto_fetched",
            return_value=(False, "error: cannot rebase: You have unstaged changes."),
        ), pytest.raises(SystemExit):
            sync_pull(args, vault, "db.sqlite")
        err = capsys.readouterr().err
        assert "Error: pull failed" in err
        assert "You have unstaged changes" in err
        assert "Hub unreachable" not in err
        assert "INSPECT" not in err
        assert "RE-CLONE" not in err

    def test_extract_conflicting_files_parses_git_output(self):
        """Unit test on the helper: various CONFLICT line shapes are matched."""
        from schist.sync import _extract_conflicting_files

        output = (
            "Auto-merging a.md\n"
            "CONFLICT (content): Merge conflict in a.md\n"
            "CONFLICT (modify/delete): b.md deleted in HEAD and modified in commit\n"
            "CONFLICT (content): Merge conflict in nested/dir/c.md\n"
            "error: Failed to merge in the changes."
        )
        files = _extract_conflicting_files(output)
        # Only "content"-style conflicts are matched (intentional — that's
        # what the regex targets). modify/delete is a different shape.
        assert files == ["a.md", "nested/dir/c.md"]

    def test_extract_conflicting_files_deduplicates(self):
        """Duplicate conflict lines are deduplicated in the returned list."""
        from schist.sync import _extract_conflicting_files

        output = (
            "CONFLICT (content): Merge conflict in foo.md\n"
            "CONFLICT (content): Merge conflict in foo.md\n"
            "CONFLICT (content): Merge conflict in bar.md\n"
        )
        assert _extract_conflicting_files(output) == ["foo.md", "bar.md"]

    def test_extract_conflicting_files_empty_on_no_match(self):
        """If git output has no CONFLICT lines (unusual but possible),
        return an empty list rather than raising."""
        from schist.sync import _extract_conflicting_files

        assert _extract_conflicting_files("fatal: something else") == []
        assert _extract_conflicting_files("") == []


# ---------------------------------------------------------------------------
# sync_push
# ---------------------------------------------------------------------------


class TestSyncPush:
    def test_non_spoke_fails(self, tmp_path, capsys):
        from schist.sync import sync_push

        vault = tmp_path / "vault"
        vault.mkdir()
        args = MagicMock()
        with pytest.raises(SystemExit):
            sync_push(args, str(vault), "db.sqlite")
        assert "not a spoke vault" in capsys.readouterr().err

    @patch("schist.sync.git_ops.has_unpushed_commits", return_value=False)
    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=False)
    def test_nothing_to_push(self, mock_changes, mock_unpushed, tmp_path, capsys):
        from schist.sync import sync_push

        vault = _make_spoke(tmp_path)
        args = MagicMock()
        sync_push(args, vault, "db.sqlite")
        assert "Nothing to push" in capsys.readouterr().out

    @patch("schist.sync.git_ops.push", return_value=(True, ""))
    @patch("schist.sync.git_ops.has_unpushed_commits", return_value=True)
    @patch("schist.sync.git_ops.commit", return_value=(True, ""))
    @patch("schist.sync.git_ops.stage_scope_files", return_value=(True, ""))
    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=True)
    @patch("subprocess.run")
    def test_diff_cached_failure_is_not_nothing_to_push(
            self, mock_run, mock_changes, mock_stage, mock_commit,
            mock_unpushed, mock_push, tmp_path, capsys):
        """#467: a non-zero `git diff --cached` prints nothing to stdout, so
        the staged list came out empty and the commit branch was skipped — a
        hard git failure reported as success with exit 0."""
        from schist.sync import sync_push

        mock_run.return_value = MagicMock(
            stdout=b"", stderr=b"fatal: not a git repository\n", returncode=128)

        vault = _make_spoke(tmp_path)
        with pytest.raises(SystemExit) as exc:
            sync_push(MagicMock(), vault, "db.sqlite")

        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "git diff --cached failed" in err
        assert "not a git repository" in err
        mock_commit.assert_not_called()
        mock_push.assert_not_called()

    @patch("schist.sync.git_ops.push", return_value=(True, ""))
    @patch("schist.sync.git_ops.has_unpushed_commits", return_value=True)
    @patch("schist.sync.git_ops.commit", return_value=(True, ""))
    @patch("schist.sync.git_ops.stage_scope_files", return_value=(True, ""))
    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=True)
    @patch("subprocess.run")
    def test_auto_commits_and_pushes(self, mock_run, mock_changes, mock_stage, mock_commit,
                                     mock_unpushed, mock_push, tmp_path, capsys):
        from schist.sync import sync_push

        # Mock git diff --cached --name-only
        mock_run.return_value = MagicMock(stdout=b"research/mario/note.md\0", returncode=0)

        vault = _make_spoke(tmp_path)
        args = MagicMock()
        sync_push(args, vault, "db.sqlite")

        mock_commit.assert_called_once()
        commit_msg = mock_commit.call_args[0][1]
        assert "sync(cluster-mario)" in commit_msg
        mock_push.assert_called_once()
        assert "Pushed to hub" in capsys.readouterr().out

    @patch("schist.sync.git_ops.push", return_value=(True, ""))
    @patch("schist.sync.git_ops.has_unpushed_commits", return_value=True)
    @patch("schist.sync.git_ops.stage_scope_files", return_value=(True, ""))
    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=True)
    @patch("subprocess.run")
    def test_stage_and_commit_run_inside_the_vault_write_lock(
            self, mock_run, mock_changes, mock_stage, mock_unpushed, mock_push,
            tmp_path, capsys):
        """#419: sync's stage → commit must hold the same vault write lock as
        add/link — commit() sweeps the whole index, and MCP's triggerSpokePush
        spawns `schist sync push` concurrently with interactive CLI writes."""
        import fcntl
        import os as _os

        from schist.sync import sync_push

        mock_run.return_value = MagicMock(stdout=b"research/mario/note.md\0", returncode=0)
        vault = _make_spoke(tmp_path)

        def assert_locked(vault_path, *_a, **_k):
            # A nonblocking flock on a fresh fd must fail while the exclusive
            # lock is held (flock is per open-file-description).
            fd = _os.open(_os.path.join(vault_path, ".schist", "write.lock"), _os.O_RDWR)
            try:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                _os.close(fd)
            return (True, "")

        with patch("schist.sync.git_ops.commit", side_effect=assert_locked) as mock_commit:
            sync_push(MagicMock(), vault, "db.sqlite")
        mock_commit.assert_called_once()
        capsys.readouterr()

    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=True)
    @patch("schist.sync.git_ops.stage_scope_files", return_value=(False, "fatal: pathspec 'global/' did not match"))
    def test_stage_failure_is_reported(self, mock_stage, mock_changes, tmp_path, capsys):
        from schist.sync import sync_push

        vault = _make_spoke(tmp_path)
        args = MagicMock()

        with pytest.raises(SystemExit) as exc:
            sync_push(args, vault, "db.sqlite")

        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "failed to stage scope" in err
        assert "pathspec" in err

    # The mock output is git's REAL relay of a pre-receive decline, not the
    # hub's bare message. #595 narrowed `_is_acl_rejection` to producer-owned
    # anchors (`^remote:\s*REJECTED:`, `^!\s*\[remote rejected\]`, or git's
    # "pre-receive hook declined"), and the old fixture
    # ("REJECTED: push contains out-of-scope writes", no `remote:` prefix)
    # satisfied none of them. It fell through to the else branch's raw
    # "Push failed:\n{output}" dump, where the word "REJECTED" from the mock
    # itself still satisfied a case-insensitive `"rejected" in err` — so the
    # test passed while `_is_acl_rejection` was never entered. Deleting the
    # ACL branch outright would not have failed it (#616).
    @patch("schist.sync.git_ops.push", return_value=(
        False,
        "remote: REJECTED: push contains out-of-scope writes\n"
        "remote: Identity: cluster-mario\n"
        " ! [remote rejected] main -> main (pre-receive hook declined)\n"))
    @patch("schist.sync.git_ops.has_unpushed_commits", return_value=True)
    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=False)
    def test_push_rejection(self, mock_changes, mock_unpushed, mock_push, tmp_path, capsys):
        from schist.sync import sync_push

        vault = _make_spoke(tmp_path)
        args = MagicMock()
        with pytest.raises(SystemExit):
            sync_push(args, vault, "db.sqlite")
        err = capsys.readouterr().err
        # Pin the HEADER the user sees, which only the ACL branch prints, not
        # a word that the raw-output dump also happens to contain.
        assert "Push rejected by hub" in err
        assert "Push failed" not in err
        # The remedies are opposite: this one needs a hub-side scope grant and
        # must never route the user to the spoke-side fix (#593).
        assert "schist sync pull" not in err

    @patch("schist.sync.git_ops.push", return_value=(False, "fatal: Could not resolve hostname"))
    @patch("schist.sync.git_ops.has_unpushed_commits", return_value=True)
    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=False)
    def test_hub_unreachable(self, mock_changes, mock_unpushed, mock_push, tmp_path, capsys):
        from schist.sync import sync_push

        vault = _make_spoke(tmp_path)
        args = MagicMock()
        with pytest.raises(SystemExit):
            sync_push(args, vault, "db.sqlite")
        err = capsys.readouterr().err
        assert "unreachable" in err.lower() or "saved locally" in err.lower()

    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=False)
    def test_push_blocks_index_lock_without_force(self, mock_changes, tmp_path, capsys):
        from schist.sync import sync_push

        vault = _make_spoke(tmp_path)
        (Path(vault) / ".git" / "index.lock").write_text("")
        args = MagicMock(force=False)

        with pytest.raises(SystemExit):
            sync_push(args, vault, "db.sqlite")

        assert "index.lock" in capsys.readouterr().err

    @patch("schist.sync.git_ops.has_unpushed_commits", return_value=False)
    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=False)
    def test_push_force_removes_index_lock(self, mock_changes, mock_unpushed, tmp_path, capsys):
        from schist.sync import sync_push

        vault = _make_spoke(tmp_path)
        lock = Path(vault) / ".git" / "index.lock"
        lock.write_text("")
        args = MagicMock(force=True)

        sync_push(args, vault, "db.sqlite")

        assert not lock.exists()
        assert "Removing stale git index.lock" in capsys.readouterr().err

    @patch("schist.sync.git_ops.ignored_scope_files", return_value=([], []))
    @patch("schist.sync.git_ops.has_unpushed_commits", return_value=False)
    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=False)
    @patch("subprocess.run")
    def test_push_force_aborts_merge_state(
        self, mock_run, mock_changes, mock_unpushed, mock_ignored, tmp_path, capsys
    ):
        from schist.sync import sync_push

        vault = _make_spoke(tmp_path)
        (Path(vault) / ".git" / "MERGE_HEAD").write_text("deadbeef\n")
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        args = MagicMock(force=True)

        sync_push(args, vault, "db.sqlite")

        calls = [call.args[0] for call in mock_run.call_args_list if call.args]
        assert ["git", "merge", "--abort"] in calls
        assert "Aborting leftover merge state" in capsys.readouterr().err

    @patch("schist.sync.git_ops.ignored_scope_files", return_value=([], []))
    @patch("schist.sync.git_ops.has_unpushed_commits", return_value=False)
    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=False)
    @patch("subprocess.run")
    def test_push_force_removes_lock_before_merge_abort(
        self, mock_run, mock_changes, mock_unpushed, mock_ignored, tmp_path, capsys
    ):
        from schist.sync import sync_push

        vault = _make_spoke(tmp_path)
        git_dir = Path(vault) / ".git"
        lock = git_dir / "index.lock"
        lock.write_text("")
        (git_dir / "MERGE_HEAD").write_text("deadbeef\n")

        def merge_abort(args, **kwargs):
            assert args == ["git", "merge", "--abort"]
            assert not lock.exists()
            return MagicMock(returncode=0, stdout="", stderr="")

        mock_run.side_effect = merge_abort
        args = MagicMock(force=True)

        sync_push(args, vault, "db.sqlite")

        err = capsys.readouterr().err
        assert "Removing stale git index.lock" in err
        assert "Aborting leftover merge state" in err

    @patch("schist.sync.git_ops.has_unpushed_commits", return_value=False)
    @patch("schist.sync.git_ops.stage_scope_files")
    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=True)
    @patch("subprocess.run")
    def test_push_surfaces_junk_skip_warning_and_proceeds(
        self, mock_run, mock_changes, mock_stage, mock_unpushed, tmp_path, capsys
    ):
        """#388: stage_scope_files' junk-skip warning reaches stderr, but the
        push flow keeps going instead of hard-failing like the #361 guard."""
        from schist import git_ops
        from schist.sync import sync_push

        vault = _make_spoke(tmp_path)
        mock_run.return_value = MagicMock(returncode=0, stdout=b"", stderr=b"")
        mock_stage.return_value = (True, (
            f"{git_ops.JUNK_SKIP_WARNING_PREFIX} under scope 'research/mario' "
            f"(OS/editor litter, never syncs to the hub): "
            f"research/mario/.DS_Store. Delete the file(s) to silence this "
            f"warning."
        ))
        args = MagicMock(force=False)

        sync_push(args, vault, "db.sqlite")

        captured = capsys.readouterr()
        assert git_ops.JUNK_SKIP_WARNING_PREFIX in captured.err
        assert "research/mario/.DS_Store" in captured.err
        assert "Nothing to push" in captured.out

    @patch("schist.sync.git_ops.has_unpushed_commits", return_value=False)
    @patch("schist.sync.git_ops.stage_scope_files")
    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=True)
    @patch("subprocess.run")
    def test_push_surfaces_each_stage_warning_line(
        self, mock_run, mock_changes, mock_stage, mock_unpushed, tmp_path, capsys
    ):
        """A junk skip and a directory outside the sparse cone arrive as two
        lines; each is printed as its own warning and the push proceeds."""
        from schist import git_ops
        from schist.sync import sync_push

        vault = _make_spoke(tmp_path)
        mock_run.return_value = MagicMock(returncode=0, stdout=b"", stderr=b"")
        mock_stage.return_value = (True, (
            f"{git_ops.JUNK_SKIP_WARNING_PREFIX} under scope 'global': notes/.DS_Store.\n"
            f"{git_ops.SPARSE_SKIP_WARNING_PREFIX}: tools/ (listed in the vault's "
            f"schist.yaml). Run `git sparse-checkout add tools` in the vault."
        ))
        sync_push(MagicMock(force=False), vault, "db.sqlite")

        err = capsys.readouterr().err
        assert f"Warning: {git_ops.JUNK_SKIP_WARNING_PREFIX}" in err
        assert f"Warning: {git_ops.SPARSE_SKIP_WARNING_PREFIX}" in err

    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=False)
    @patch("subprocess.run")
    def test_push_force_keeps_merge_head_when_abort_fails(
        self, mock_run, mock_changes, tmp_path, capsys
    ):
        from schist.sync import sync_push

        vault = _make_spoke(tmp_path)
        merge_head = Path(vault) / ".git" / "MERGE_HEAD"
        merge_head.write_text("deadbeef\n")
        mock_run.return_value = MagicMock(returncode=128, stdout="", stderr="fatal: unresolved merge")
        args = MagicMock(force=True)

        with pytest.raises(SystemExit):
            sync_push(args, vault, "db.sqlite")

        assert merge_head.exists()
        err = capsys.readouterr().err
        assert "could not clear merge state" in err
        assert "resolve or abort the merge manually" in err


class TestStageScopeFiles:
    def test_global_scope_stages_existing_canonical_dirs(self, tmp_path):
        from schist import git_ops

        vault = tmp_path / "vault"
        vault.mkdir()
        subprocess.run(["git", "init"], cwd=vault, check=True, capture_output=True, text=True)
        subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=vault, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=vault, check=True)
        (vault / "concepts").mkdir()
        (vault / "notes").mkdir()
        (vault / "concepts" / "existing.md").write_text("before\n", encoding="utf-8")
        subprocess.run(["git", "add", "concepts/existing.md"], cwd=vault, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=vault, check=True, capture_output=True, text=True)

        (vault / "concepts" / "existing.md").write_text("after\n", encoding="utf-8")

        ok, output = git_ops.stage_scope_files(str(vault), "global")

        assert ok, output
        staged = subprocess.run(
            ["git", "diff", "--cached", "--name-only"],
            cwd=vault, check=True, capture_output=True, text=True,
        ).stdout.splitlines()
        assert staged == ["concepts/existing.md"]

    def test_global_scope_with_no_content_dirs_is_noop_success(self, tmp_path):
        from schist import git_ops

        vault = tmp_path / "vault"
        vault.mkdir()
        subprocess.run(["git", "init"], cwd=vault, check=True, capture_output=True, text=True)

        ok, output = git_ops.stage_scope_files(str(vault), "global")

        assert ok is True
        assert output == ""

    def test_global_scope_stages_deleted_tracked_file(self, tmp_path):
        from schist import git_ops

        vault = tmp_path / "vault"
        vault.mkdir()
        subprocess.run(["git", "init"], cwd=vault, check=True, capture_output=True, text=True)
        subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=vault, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=vault, check=True)
        (vault / "concepts").mkdir()
        tracked = vault / "concepts" / "gone.md"
        tracked.write_text("before\n", encoding="utf-8")
        subprocess.run(["git", "add", "concepts/gone.md"], cwd=vault, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=vault, check=True, capture_output=True, text=True)
        tracked.unlink()
        (vault / "concepts").rmdir()

        ok, output = git_ops.stage_scope_files(str(vault), "global")

        assert ok, output
        staged = subprocess.run(
            ["git", "diff", "--cached", "--name-status"],
            cwd=vault, check=True, capture_output=True, text=True,
        ).stdout.strip()
        assert staged == "D\tconcepts/gone.md"


# ---------------------------------------------------------------------------
# _rebuild_index side-table preservation
# ---------------------------------------------------------------------------


def _init_vault_with_schema(
    tmp_path: Path, *, vault_yaml_body: str | None = None
) -> tuple[str, str]:
    """Set up a minimal vault + run a real ingest so schist.db exists with
    the current schema.sql applied. Returns (vault_path, db_path).

    If `vault_yaml_body` is provided, it's written to vault.yaml before the
    first rebuild.
    """
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "notes").mkdir()
    (vault / "concepts").mkdir()
    # One real markdown file so ingest has something to insert into docs
    (vault / "notes" / "2026-01-01-seed.md").write_text(
        "---\ntitle: seed\ndate: '2026-01-01'\nstatus: draft\n---\n\nSeed body.\n"
    )
    if vault_yaml_body is not None:
        (vault / "vault.yaml").write_text(vault_yaml_body)
    db_path = str(vault / ".schist" / "schist.db")
    (vault / ".schist").mkdir()

    # Run _rebuild_index once to lay down the schema + seed doc row
    from schist.sync import _rebuild_index

    _rebuild_index(str(vault), db_path)
    if not Path(db_path).exists():
        pytest.skip("ingest.py unavailable — can't set up the rebuild preservation tests")
    return str(vault), db_path


class TestRebuildIndexSideTablePreservation:
    def test_concept_aliases_survive_rebuild(self, tmp_path):
        """Rows in concept_aliases must survive a second _rebuild_index."""
        import sqlite3
        from schist.sync import _rebuild_index

        vault, db_path = _init_vault_with_schema(tmp_path)
        concepts = Path(vault) / "concepts"
        concepts.mkdir(exist_ok=True)
        (concepts / "backprop.md").write_text(
            "---\nconcept: backprop\ntitle: Backprop\n---\n\nShort form.\n"
        )
        (concepts / "backpropagation.md").write_text(
            "---\nconcept: backpropagation\ntitle: Backpropagation\n---\n\nCanonical.\n"
        )
        _rebuild_index(vault, db_path)

        # Insert a concept_alias row into the existing DB
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "INSERT INTO concept_aliases "
                "(duplicate_slug, canonical_slug, reason, created_by) "
                "VALUES (?, ?, ?, ?)",
                ("backprop", "backpropagation", "short form", "tester"),
            )
            conn.commit()
        finally:
            conn.close()

        # Rebuild (simulates spoke pull)
        _rebuild_index(vault, db_path)

        # Row should still be there
        conn = sqlite3.connect(db_path)
        try:
            rows = conn.execute(
                "SELECT duplicate_slug, canonical_slug, reason, created_by "
                "FROM concept_aliases"
            ).fetchall()
        finally:
            conn.close()

        assert rows == [("backprop", "backpropagation", "short form", "tester")]

    def test_stale_concept_alias_pruned_on_rebuild(self, tmp_path):
        """A dangling concept_alias (endpoint not in the rebuilt concepts
        table) must NOT survive a rebuild — the rebuild/spoke-pull path must
        prune it just like the in-place ingest commit path. Regression for
        issue #213."""
        import sqlite3
        from schist.sync import _rebuild_index

        vault, db_path = _init_vault_with_schema(tmp_path)
        concepts = Path(vault) / "concepts"
        concepts.mkdir(exist_ok=True)
        # Only ONE endpoint exists as a concept; the alias below references a
        # canonical_slug ("backpropagation") that has no concept file, so it is
        # a dangling-FK row once the concepts table is rebuilt.
        (concepts / "backprop.md").write_text(
            "---\nconcept: backprop\ntitle: Backprop\n---\n\nShort form.\n"
        )
        _rebuild_index(vault, db_path)

        # Insert a dangling alias directly (bypasses ingest's prune)
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "INSERT INTO concept_aliases "
                "(duplicate_slug, canonical_slug, reason, created_by) "
                "VALUES (?, ?, ?, ?)",
                ("backprop", "backpropagation", "dangling", "tester"),
            )
            conn.commit()
        finally:
            conn.close()

        # Rebuild (simulates spoke pull) — the dangling row must be pruned,
        # not copied forward.
        _rebuild_index(vault, db_path)

        conn = sqlite3.connect(db_path)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM concept_aliases"
            ).fetchone()[0]
        finally:
            conn.close()

        assert count == 0, "dangling alias survived rebuild — #213 regression"

    def test_self_referential_alias_pruned_on_rebuild(self, tmp_path):
        """A legacy self-row (x→x) must not be copied back by the rebuild
        path. ingest's self-row sweep runs BEFORE _preserve_side_tables, so
        without the mirrored DELETE here the backup would reintroduce the row
        on every spoke pull (#490/#495, one-sided-parity ladder)."""
        import sqlite3
        from schist.sync import _rebuild_index

        vault, db_path = _init_vault_with_schema(tmp_path)
        concepts = Path(vault) / "concepts"
        concepts.mkdir(exist_ok=True)
        (concepts / "backprop.md").write_text(
            "---\nconcept: backprop\ntitle: Backprop\n---\n\nShort form.\n"
        )
        (concepts / "backpropagation.md").write_text(
            "---\nconcept: backpropagation\ntitle: Backpropagation\n---\n\nCanonical.\n"
        )
        _rebuild_index(vault, db_path)

        conn = sqlite3.connect(db_path)
        try:
            conn.executemany(
                "INSERT INTO concept_aliases "
                "(duplicate_slug, canonical_slug, reason, created_by) "
                "VALUES (?, ?, ?, ?)",
                [
                    ("backprop", "backpropagation", "valid", "tester"),
                    ("backpropagation", "backpropagation", "legacy self-row", "tester"),
                ],
            )
            conn.commit()
        finally:
            conn.close()

        _rebuild_index(vault, db_path)

        conn = sqlite3.connect(db_path)
        try:
            rows = conn.execute(
                "SELECT duplicate_slug, canonical_slug FROM concept_aliases"
            ).fetchall()
        finally:
            conn.close()

        assert rows == [("backprop", "backpropagation")]

    def test_rebuild_ok_with_no_prior_db(self, tmp_path):
        """First rebuild (no backup) should succeed with no side-table data."""
        import sqlite3
        from schist.sync import _rebuild_index

        vault = tmp_path / "vault"
        vault.mkdir()
        (vault / "notes").mkdir()
        (vault / ".schist").mkdir()
        (vault / "notes" / "2026-01-01-seed.md").write_text(
            "---\ntitle: seed\ndate: '2026-01-01'\nstatus: draft\n---\n\nBody.\n"
        )
        db_path = str(vault / ".schist" / "schist.db")

        _rebuild_index(str(vault), db_path)

        if not Path(db_path).exists():
            pytest.skip("ingest.py unavailable")

        conn = sqlite3.connect(db_path)
        try:
            # Side table should exist and be empty
            assert conn.execute("SELECT COUNT(*) FROM concept_aliases").fetchone()[0] == 0
        finally:
            conn.close()

    def test_rebuild_handles_missing_side_table_in_backup(self, tmp_path):
        """Older DB format without `concept_aliases` should not crash the
        rebuild — the missing table should be skipped silently."""
        import sqlite3
        from schist.sync import _rebuild_index

        vault, db_path = _init_vault_with_schema(tmp_path)

        # Simulate an older DB format by dropping concept_aliases
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("DROP TABLE concept_aliases")
            conn.commit()
        finally:
            conn.close()

        # Rebuild should still succeed (missing table in backup is skipped)
        _rebuild_index(vault, db_path)

        # New DB should have the fresh (empty) concept_aliases table
        conn = sqlite3.connect(db_path)
        try:
            count = conn.execute("SELECT COUNT(*) FROM concept_aliases").fetchone()[0]
            assert count == 0
        finally:
            conn.close()

    def test_side_table_columns_list_is_complete(self, tmp_path):
        """Guard test: if schema.sql adds a column to concept_aliases, the
        hardcoded column list in sync.py must be updated too. This test
        reads the actual schema from a fresh DB and compares against the
        hardcoded list.
        """
        import sqlite3
        from schist.sync import _SIDE_TABLE_COLUMNS

        vault, db_path = _init_vault_with_schema(tmp_path)

        conn = sqlite3.connect(db_path)
        try:
            for table, expected_cols in _SIDE_TABLE_COLUMNS.items():
                rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
                actual_cols = tuple(r[1] for r in rows)
                assert actual_cols == expected_cols, (
                    f"{table}: schema.sql and sync.py disagree.\n"
                    f"  schema.sql columns: {actual_cols}\n"
                    f"  sync.py columns:    {expected_cols}\n"
                    f"  Update _SIDE_TABLE_COLUMNS in cli/schist/sync.py."
                )
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Seed-vault template — flat default + content-axis writes
# ---------------------------------------------------------------------------


class TestBuildSeedVault:
    def test_seed_uses_flat_scope_convention(self):
        from schist.sync import _build_seed_vault

        data = _build_seed_vault(name="hub-x", participants=["alice", "bob"])
        assert data["scope_convention"] == "flat"

    def test_seed_participants_default_scope_global(self):
        from schist.sync import _build_seed_vault

        data = _build_seed_vault(name="hub-x", participants=["alice", "bob"])
        for p in data["participants"]:
            assert p["default_scope"] == "global", p

    def test_seed_write_list_is_content_axis(self):
        from schist.sync import _build_seed_vault

        data = _build_seed_vault(name="hub-x", participants=["alice"])
        expected = ["research", "concepts", "decisions", "notes", "ops", "papers"]
        assert data["access"]["alice"]["write"] == expected

    def test_seed_validates_under_acl_parser(self):
        """Generated seed must round-trip through parse_vault_data without errors."""
        from schist.acl import parse_vault_data
        from schist.sync import _build_seed_vault

        data = _build_seed_vault(name="hub-x", participants=["alice", "bob"])
        acl = parse_vault_data(data)
        assert acl.scope_convention == "flat"
        assert acl.get_participant("alice").default_scope == "global"


class TestBuildStandaloneVault:
    def test_standalone_uses_flat_scope_convention(self):
        from schist.sync import _build_standalone_vault

        data = _build_standalone_vault(name="v", identity="local")
        assert data["scope_convention"] == "flat"

    def test_standalone_validates_under_acl_parser(self):
        from schist.acl import parse_vault_data
        from schist.sync import _build_standalone_vault

        data = _build_standalone_vault(name="v", identity="local")
        acl = parse_vault_data(data)
        assert acl.scope_convention == "flat"


class TestRebuildIndexWalSafety:
    """#254 follow-up: _rebuild_index must move/delete the -wal/-shm siblings
    with the main DB file, or a WAL DB whose close-checkpoint was blocked
    (an MCP reader open at ingest-close time) silently loses its index."""

    def test_aliases_survive_rebuild_when_index_lives_in_wal(self, tmp_path):
        import sqlite3
        from schist.sync import _rebuild_index

        vault, db_path = _init_vault_with_schema(tmp_path)
        # Alias endpoints must exist as concepts or the #213 dangling-FK
        # prune (not the WAL handling under test) removes the row.
        concepts = Path(vault) / "concepts"
        (concepts / "bp.md").write_text(
            "---\nconcept: bp\ntitle: BP\n---\n\nShort form.\n"
        )
        (concepts / "backpropagation.md").write_text(
            "---\nconcept: backpropagation\ntitle: Backpropagation\n---\n\nCanonical.\n"
        )
        _rebuild_index(vault, db_path)

        # Put an alias row in, then force the "entire index in the -wal"
        # state: a read-only connection with an active statement blocks the
        # writer's close-checkpoint, and a read-only close can't checkpoint.
        writer = sqlite3.connect(db_path)
        writer.execute(
            "INSERT INTO concept_aliases "
            "(duplicate_slug, canonical_slug, reason, created_by) "
            "VALUES ('bp', 'backpropagation', 'short', 'tester')"
        )
        writer.commit()
        reader = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        cursor = reader.execute("SELECT id FROM docs")
        writer.close()
        cursor.fetchall()
        reader.close()

        wal = Path(f"{db_path}-wal")
        assert wal.exists() and wal.stat().st_size > 0, (
            "test precondition failed: expected the index to be left in the -wal"
        )

        _rebuild_index(vault, db_path)

        conn = sqlite3.connect(db_path)
        try:
            rows = conn.execute(
                "SELECT duplicate_slug, canonical_slug FROM concept_aliases"
            ).fetchall()
        finally:
            conn.close()
        assert ("bp", "backpropagation") in rows
        # No orphaned backup or sibling files left behind
        assert not Path(f"{db_path}.bak").exists()
        assert not Path(f"{db_path}.bak-wal").exists()

    def test_failed_rebuild_restores_backup_without_replaying_stray_wal(self, tmp_path, capsys):
        import sqlite3
        from unittest.mock import patch as _patch
        from schist.sync import _rebuild_index

        vault, db_path = _init_vault_with_schema(tmp_path)
        conn = sqlite3.connect(db_path)
        old_docs = conn.execute("SELECT id FROM docs ORDER BY id").fetchall()
        conn.close()

        def poison_then_fail(vault_path, db):
            # Mimic a rebuild that dies after ingest wrote at the live path
            # (e.g. _preserve_side_tables raising): a fresh WAL DB whose data
            # sits in its -wal file.
            c = sqlite3.connect(db)
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("CREATE TABLE junk (x)")
            c.execute("INSERT INTO junk VALUES (1)")
            c.commit()
            # Leave the connection open so close-checkpointing can't fold the
            # -wal back into the main file, then abandon it.
            raise RuntimeError("boom after partial write")

        with _patch("schist.sqlite_query._run_ingest", side_effect=poison_then_fail):
            _rebuild_index(vault, db_path)

        assert "index rebuild failed" in capsys.readouterr().err
        conn = sqlite3.connect(db_path)
        try:
            docs = conn.execute("SELECT id FROM docs ORDER BY id").fetchall()
            tables = {
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
        finally:
            conn.close()
        assert docs == old_docs
        assert "junk" not in tables, "failed ingest's -wal was replayed into the restored backup"
        assert not Path(f"{db_path}.bak").exists()


class TestMoveDbWithWalAtomicity:
    """#254 /review finding: _move_db_with_wal must not leave a half-moved
    set (a stray -wal at a path a fresh DB later reuses) if one rename fails."""

    def test_partial_move_rolls_back_to_source(self, tmp_path, monkeypatch):
        import schist.sync as sync

        src = tmp_path / "schist.db"
        dst = tmp_path / "schist.db.bak"
        src.write_bytes(b"main")
        Path(f"{src}-wal").write_bytes(b"wal")
        Path(f"{src}-shm").write_bytes(b"shm")

        real_rename = Path.rename

        def flaky_rename(self, target):
            # Fail specifically on the main-file move (siblings move first),
            # so at least one sibling has already been renamed to dst.
            if self == src:
                raise OSError("simulated rename failure")
            return real_rename(self, target)

        monkeypatch.setattr(Path, "rename", flaky_rename)
        with pytest.raises(OSError):
            sync._move_db_with_wal(src, dst)
        monkeypatch.undo()

        # Everything rolled back to src; nothing orphaned at dst.
        assert src.exists() and Path(f"{src}-wal").exists() and Path(f"{src}-shm").exists()
        assert not dst.exists()
        assert not Path(f"{dst}-wal").exists()
        assert not Path(f"{dst}-shm").exists()

    def test_rebuild_aborts_intact_when_backup_move_fails(self, tmp_path, monkeypatch, capsys):
        import sqlite3
        import schist.sync as sync

        vault, db_path = _init_vault_with_schema(tmp_path)
        conn = sqlite3.connect(db_path)
        before = conn.execute("SELECT id FROM docs ORDER BY id").fetchall()
        conn.close()

        def always_fail(src, dst):
            raise OSError("simulated backup failure")

        monkeypatch.setattr(sync, "_move_db_with_wal", always_fail)
        sync._rebuild_index(vault, db_path)
        monkeypatch.undo()

        # The ingest itself now succeeds into staging; it is the swap that
        # cannot proceed once the backup move fails, so the warning names the
        # swap rather than the rebuild.
        assert "index swap skipped (backup failed)" in capsys.readouterr().err
        conn = sqlite3.connect(db_path)
        try:
            after = conn.execute("SELECT id FROM docs ORDER BY id").fetchall()
        finally:
            conn.close()
        assert after == before  # existing index left intact, not overwritten


# ---------------------------------------------------------------------------
# _run_git_cleanup timeouts (#321)
# ---------------------------------------------------------------------------


class TestRunGitCleanupTimeout:
    def test_cleanup_commands_carry_timeout(self):
        from schist.sync import _run_git_cleanup

        calls = []

        def _record(*args, **kwargs):
            calls.append((args[0], kwargs.get("timeout")))
            return subprocess.CompletedProcess(args[0], 0, stdout="", stderr="")

        with patch("subprocess.run", side_effect=_record):
            _run_git_cleanup("/tmp/vault", ["merge", "--abort"])

        assert calls, "expected a git subprocess call"
        for argv, timeout in calls:
            assert timeout is not None and timeout > 0, f"{argv} ran with no timeout"

    def test_timeout_returns_failed_process_not_exception(self):
        """A stalled abort must come back as a failed CompletedProcess so the
        callers' existing returncode/stderr handling still applies."""
        from schist.sync import _run_git_cleanup

        def _stall(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs.get("timeout"))

        with patch("subprocess.run", side_effect=_stall):
            result = _run_git_cleanup("/tmp/vault", ["rebase", "--abort"])

        assert result.returncode != 0
        assert "timed out" in result.stderr

    def test_stalled_abort_falls_back_to_rebase_quit(self, tmp_path, capsys):
        """The abort-times-out path must reach the existing --quit fallback
        instead of hanging or crashing."""
        from schist.sync import _cleanup_rebase_state

        def _abort_stalls_quit_succeeds(*args, **kwargs):
            argv = args[0]
            if "--abort" in argv:
                raise subprocess.TimeoutExpired(cmd=argv, timeout=kwargs.get("timeout"))
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        with patch("subprocess.run", side_effect=_abort_stalls_quit_succeeds):
            _cleanup_rebase_state(str(tmp_path))  # must not sys.exit


# ---------------------------------------------------------------------------
# sync_push error classification (#321)
# ---------------------------------------------------------------------------


class TestPushErrorClassification:
    @pytest.mark.parametrize("stderr", [
        "fatal: unable to access 'https://pi.local/vault.git/': "
        "Could not resolve host: pi.local",
        "ssh: connect to host pi.local port 22: Connection refused\n"
        "fatal: Could not read from remote repository.",
        "ssh: connect to host pi.local port 22: Operation timed out",
        "fatal: unable to access 'https://pi.local/vault.git/': "
        "Failed to connect to pi.local port 443: No route to host",
        "ssh: Could not resolve hostname schist-hub: "
        "Temporary failure in name resolution",
    ])
    def test_network_stderr_is_classified_unreachable(self, stderr):
        from schist.sync import _is_network_error

        assert _is_network_error(stderr) is True

    @pytest.mark.parametrize("stderr", [
        "fatal: invalid refspec ''",
        "fatal: You are not currently on a branch.",
        "error: src refspec main does not match any\n"
        "error: failed to push some refs to 'pi:vault.git'",
        "fatal: bad object HEAD",
    ])
    def test_local_fatal_stderr_is_not_unreachable(self, stderr):
        """#321: `fatal:` alone is not network evidence — git stamps it on
        purely local failures (bad refspec, detached HEAD, corruption)."""
        from schist.sync import _is_network_error

        assert _is_network_error(stderr) is False

    @patch("schist.sync.git_ops.push", return_value=(False, "fatal: invalid refspec ''"))
    @patch("schist.sync.git_ops.has_unpushed_commits", return_value=True)
    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=False)
    def test_local_push_failure_surfaces_real_stderr(
        self, mock_changes, mock_unpushed, mock_push, tmp_path, capsys
    ):
        """A local refspec error must NOT claim 'Hub unreachable' and must put
        git's actual stderr front and center."""
        from schist.sync import sync_push

        vault = _make_spoke(tmp_path)
        args = MagicMock()
        with pytest.raises(SystemExit):
            sync_push(args, vault, "db.sqlite")

        err = capsys.readouterr().err
        assert "unreachable" not in err.lower()
        assert "Push failed" in err
        assert "invalid refspec" in err

    @patch("schist.sync.git_ops.push",
           return_value=(False, "ssh: connect to host pi.local port 22: Connection refused"))
    @patch("schist.sync.git_ops.has_unpushed_commits", return_value=True)
    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=False)
    def test_ssh_transport_failure_still_reported_unreachable(
        self, mock_changes, mock_unpushed, mock_push, tmp_path, capsys
    ):
        from schist.sync import sync_push

        vault = _make_spoke(tmp_path)
        args = MagicMock()
        with pytest.raises(SystemExit):
            sync_push(args, vault, "db.sqlite")

        err = capsys.readouterr().err
        assert "unreachable" in err.lower()
        assert "Connection refused" in err

    @pytest.mark.parametrize("stderr", [
        # #511's forced command refuses before receive-pack starts, so there
        # is no pre-receive hook and no "declined" wrapper — matching
        # SHELL_REFUSAL_RE in mcp-server/src/tools.ts (#597).
        "schist-shell: key for 'dragonfly' is confined to repository "
        "'/home/eleven/git/schist-vault.git' — access to "
        "'/home/eleven/git/other.git' denied.\n"
        "fatal: Could not read from remote repository.",
        "schist-shell: command not permitted for pinned key 'dragonfly': "
        "git-upload-archive\n"
        "fatal: Could not read from remote repository.",
    ])
    def test_shell_refusal_is_an_acl_rejection(self, stderr):
        from schist.sync import _is_acl_rejection

        assert _is_acl_rejection(stderr) is True

    def test_shell_exec_failure_is_not_an_acl_rejection(self):
        """The negative lookahead: an execvp OSError is a hub-side operational
        fault (missing binary), not an authorization decision the spoke
        cannot fix by itself — must not be reported as a refusal."""
        from schist.sync import _is_acl_rejection

        assert _is_acl_rejection(
            "schist-shell: failed to exec git shell: [Errno 2] "
            "No such file or directory") is False

    @patch("schist.sync.git_ops.push", return_value=(False, (
        "schist-shell: key for 'dragonfly' is confined to repository "
        "'/home/eleven/git/schist-vault.git' — access to "
        "'/home/eleven/git/other.git' denied.\n"
        "fatal: Could not read from remote repository.")))
    @patch("schist.sync.git_ops.has_unpushed_commits", return_value=True)
    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=False)
    def test_shell_refusal_reports_hub_rejection_not_a_local_push_failure(
        self, mock_changes, mock_unpushed, mock_push, tmp_path, capsys
    ):
        """Before the fix, this fell through to the generic 'other' branch
        and printed 'Push failed:', sending the user to debug their own
        clone for something only a hub-side authorized_keys fix resolves."""
        from schist.sync import sync_push

        vault = _make_spoke(tmp_path)
        args = MagicMock()
        with pytest.raises(SystemExit):
            sync_push(args, vault, "db.sqlite")

        err = capsys.readouterr().err
        assert "Push rejected by hub" in err
        assert "Push failed:" not in err


# ---------------------------------------------------------------------------
# .schist/ gitignore coverage (#309)
# ---------------------------------------------------------------------------


class TestSchistGitignore:
    @patch("schist.sync.git_ops.clone_shallow")
    @patch("schist.sync.git_ops.setup_sparse_checkout", return_value=(True, ""))
    @patch("schist.sync._rebuild_index")
    def test_spoke_exclude_covers_schist_dir(
        self, mock_ingest, mock_sparse, mock_clone, tmp_path
    ):
        """#309: the spoke's .git/info/exclude must ignore the whole .schist/
        runtime dir (SQLite index + WAL), not just spoke.yaml."""
        from schist.sync import init_spoke

        dest = str(tmp_path / "spoke")
        args = MagicMock(hub="git@pi:vault.git", scope="research/mario",
                         identity="cluster-mario")

        def create_at_arg(hub_url, dest_path, *a, **kw):
            Path(dest_path).mkdir(parents=True, exist_ok=True)
            (Path(dest_path) / ".git" / "info").mkdir(parents=True)
            return True, ""
        mock_clone.side_effect = create_at_arg

        init_spoke(args, dest, str(tmp_path / "db.sqlite"))

        lines = [
            line.strip()
            for line in (Path(dest) / ".git" / "info" / "exclude").read_text().splitlines()
        ]
        assert ".schist/" in lines
        assert ".schist/spoke.yaml" in lines

    def test_ensure_ignore_lines_idempotent(self, tmp_path):
        from schist.sync import _ensure_ignore_lines

        path = tmp_path / "exclude"
        _ensure_ignore_lines(path, [".schist/", ".schist/spoke.yaml"], comment="schist")
        first = path.read_text()

        _ensure_ignore_lines(path, [".schist/", ".schist/spoke.yaml"], comment="schist")

        assert path.read_text() == first
        assert first.splitlines().count(".schist/") == 1

    def test_ensure_ignore_lines_preserves_existing_content(self, tmp_path):
        from schist.sync import _ensure_ignore_lines

        path = tmp_path / "exclude"
        path.write_text("*.swp\n")
        _ensure_ignore_lines(path, [".schist/"])

        text = path.read_text()
        assert "*.swp" in text
        assert ".schist/" in text.splitlines()


class TestUtf8FileIoUnderAsciiLocale:
    """#869, #848: files the init paths read and write are UTF-8 whatever the
    locale codec is."""

    def test_ensure_ignore_lines_reads_and_appends_utf8(self, tmp_path, run_in_ascii_locale):
        path = tmp_path / ".gitignore"
        path.write_bytes("# Björn's scratch\n*.swp\n".encode("utf-8"))
        out = run_in_ascii_locale(
            "import sys; from pathlib import Path; from schist.sync import _ensure_ignore_lines; "
            "_ensure_ignore_lines(Path(sys.argv[1]), ['.schist/'], comment='n' + chr(0xe9) + 'e')",
            str(path),
        )
        assert out.returncode == 0, out.stderr
        assert path.read_bytes().decode("utf-8") == (
            "# Björn's scratch\n*.swp\n\n# née\n.schist/\n"
        )

    def test_ensure_ignore_lines_tolerates_a_non_utf8_existing_file(
        self, tmp_path, run_in_ascii_locale
    ):
        path = tmp_path / ".gitignore"
        path.write_bytes(b"# Bj\xf6rn\n*.swp\n")
        out = run_in_ascii_locale(
            "import sys; from pathlib import Path; from schist.sync import _ensure_ignore_lines; "
            "_ensure_ignore_lines(Path(sys.argv[1]), ['*.swp', '.schist/'])",
            str(path),
        )
        assert out.returncode == 0, out.stderr
        # Append-only: the bytes already on disk are not rewritten.
        assert path.read_bytes() == b"# Bj\xf6rn\n*.swp\n\n.schist/\n"

    def test_a_pinned_hook_with_non_ascii_text_stays_pinned(self, tmp_path, run_in_ascii_locale):
        hook = tmp_path / "post-commit"
        hook.write_bytes(
            "#!/bin/sh\n# schist-hook-version: pinned\n# Kündigung\n".encode("utf-8")
        )
        out = run_in_ascii_locale(
            "import sys; from pathlib import Path; from schist.sync import _hook_pinned; "
            "print(_hook_pinned(Path(sys.argv[1])))",
            str(hook),
        )
        assert out.returncode == 0, out.stderr
        assert out.stdout.strip() == "True"


    def test_a_pinned_hook_with_a_non_utf8_byte_stays_pinned_and_doctor_agrees(self, tmp_path):
        from schist.doctor import _installed_hook_version
        from schist.sync import _hook_pinned

        hook = tmp_path / "post-commit"
        hook.write_bytes(b"#!/bin/sh\n# schist-hook-version: pinned\n# K\xfcndigung\n")
        assert _hook_pinned(hook) is True
        assert _installed_hook_version(hook) == "pinned"

    def test_a_utf16_ignore_file_is_refused_not_appended_to(self, tmp_path):
        from schist.sync import _InitError, _ensure_ignore_lines

        path = tmp_path / ".gitignore"
        original = "*.swp\n".encode("utf-16")
        path.write_bytes(original)
        with pytest.raises(_InitError, match="not UTF-8 text"):
            _ensure_ignore_lines(path, [".schist/"])
        assert path.read_bytes() == original

    @patch("schist.sync.git_ops.clone_shallow")
    @patch("schist.sync.git_ops.setup_sparse_checkout", return_value=(True, ""))
    @patch("schist.sync._rebuild_index")
    def test_init_spoke_with_a_utf16_exclude_file_cleans_up_and_exits_1(
        self, mock_index, mock_sparse, mock_clone, tmp_path, capsys
    ):
        from schist.sync import init_spoke

        def clone_with_utf16_exclude(hub_url, dest_path, *a, **kw):
            info = Path(dest_path) / ".git" / "info"
            info.mkdir(parents=True)
            (info / "exclude").write_bytes("*.swp\n".encode("utf-16"))
            return True, ""
        mock_clone.side_effect = clone_with_utf16_exclude

        dest = tmp_path / "spoke"
        args = MagicMock(hub="git@pi:vault.git", scope="s", identity="id")
        with pytest.raises(SystemExit) as exc:
            init_spoke(args, str(dest), str(tmp_path / "db.sqlite"))
        assert exc.value.code == 1
        assert "not UTF-8 text" in capsys.readouterr().err
        assert not dest.exists()
        assert not list(tmp_path.glob(".spoke.init-*"))

    def test_init_hub_writes_the_utf8_hook_and_vault_yaml(
        self, tmp_path, run_in_ascii_locale
    ):
        from schist.sync import PRE_RECEIVE_HOOK

        hub = tmp_path / "hub.git"
        out = run_in_ascii_locale(
            "import sys; from types import SimpleNamespace; from schist.sync import init_hub; "
            "init_hub(SimpleNamespace(name='vault', participant=['alpha']), sys.argv[1])",
            str(hub),
        )
        assert out.returncode == 0, out.stderr
        assert (hub / "hooks" / "pre-receive").read_bytes().decode("utf-8") == PRE_RECEIVE_HOOK
        shown = subprocess.run(
            ["git", "-C", str(hub), "show", "main:vault.yaml"],
            capture_output=True, check=True,
        ).stdout.decode("utf-8")
        assert yaml.safe_load(shown)["name"] == "vault"


def test_rebuild_index_leaves_live_db_on_lock_contention(tmp_path, monkeypatch):
    """#354 review (MAJOR): a concurrent writer that owns the live DB must
    never be clobbered by our rebuild — doing so lands the writer's commit in
    an unlinked inode and vanishes its index (#330).

    The original form of this hazard is now unreachable: the rebuild builds
    into a staging DB and no longer moves the live one aside, so there is no
    window in which a writer can take over a vacated db_path and no stale
    backup to restore over it. The guarantee still needs a test, so writer B
    here owns db_path throughout and the assertion is that a lock-failed
    rebuild leaves it exactly as B left it."""
    import sqlite3

    from schist import sqlite_query as sq
    from schist import sync as sync_mod

    db_path = tmp_path / "schist.db"
    stale = sqlite3.connect(db_path)
    stale.execute("CREATE TABLE docs (id TEXT PRIMARY KEY)")
    stale.execute("INSERT INTO docs VALUES ('stale')")
    stale.commit()
    stale.close()

    def _writer_b_then_lock(vault_path, dbp):
        # Concurrent writer B owns the live DB...
        b = sqlite3.connect(db_path)
        b.execute("DROP TABLE IF EXISTS docs")
        b.execute("CREATE TABLE docs (id TEXT PRIMARY KEY)")
        b.execute("INSERT INTO docs VALUES ('b-fresh')")
        b.commit()
        b.close()
        # ...and our ingest loses the race with a lock.
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(sq, "_run_ingest", _writer_b_then_lock)

    sync_mod._rebuild_index(str(tmp_path / "vault"), str(db_path))

    conn = sqlite3.connect(db_path)
    try:
        rows = {r[0] for r in conn.execute("SELECT id FROM docs")}
    finally:
        conn.close()

    # Live DB untouched; stale backup was NOT restored over it.
    assert rows == {"b-fresh"}


def test_rebuild_index_restores_backup_on_non_lock_failure(tmp_path, monkeypatch):
    """Complement: a genuine (non-lock) ingest failure still restores the
    stale backup so the user keeps an index rather than none."""
    import sqlite3

    from schist import sqlite_query as sq
    from schist import sync as sync_mod

    db_path = tmp_path / "schist.db"
    stale = sqlite3.connect(db_path)
    stale.execute("CREATE TABLE docs (id TEXT PRIMARY KEY)")
    stale.execute("INSERT INTO docs VALUES ('stale')")
    stale.commit()
    stale.close()

    def _boom(vault_path, dbp):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(sq, "_run_ingest", _boom)

    sync_mod._rebuild_index(str(tmp_path / "vault"), str(db_path))

    conn = sqlite3.connect(db_path)
    try:
        rows = {r[0] for r in conn.execute("SELECT id FROM docs")}
    finally:
        conn.close()

    assert rows == {"stale"}


def test_hooks_reinstall_refuses_external_directory(tmp_path):
    from schist import sync
    from schist.doctor import check_hooks_path
    vault = tmp_path / "vault"
    subprocess.run(["git", "init", str(vault)], check=True, capture_output=True)
    external = tmp_path / "shared"
    subprocess.run(["git", "-C", str(vault), "config", "core.hooksPath", str(external)], check=True)
    with pytest.raises(SystemExit):
        sync.hooks_reinstall(types.SimpleNamespace(force=True), str(vault), "")
    assert not external.exists()
    assert "manually" in check_hooks_path(str(vault)).fix


def test_hooks_reinstall_retrofits_schist_exclude(tmp_path):
    """#354 review (MAJOR): spokes initialized before #309 only pass through
    hooks_reinstall on upgrade — that is their catch-up path for the .schist/
    exclude, so an existing spoke stops leaking schist.db into `git add -A`."""
    from schist.sync import hooks_reinstall

    target = tmp_path / "spoke"
    subprocess.run(["git", "init", "-q", str(target)], check=True)

    hooks_reinstall(MagicMock(force=False), str(target), str(tmp_path / "db.sqlite"))

    lines = [
        line.strip()
        for line in (target / ".git" / "info" / "exclude").read_text().splitlines()
    ]
    assert ".schist/" in lines


def test_hooks_reinstall_exclude_retrofit_idempotent(tmp_path):
    """Re-running the upgrade path never duplicates the exclude entries."""
    from schist.sync import hooks_reinstall

    target = tmp_path / "spoke"
    subprocess.run(["git", "init", "-q", str(target)], check=True)

    hooks_reinstall(MagicMock(force=False), str(target), str(tmp_path / "db.sqlite"))
    hooks_reinstall(MagicMock(force=False), str(target), str(tmp_path / "db.sqlite"))

    lines = (target / ".git" / "info" / "exclude").read_text().splitlines()
    assert lines.count(".schist/") == 1


def _spoke_with_pre_commit(tmp_path, body: str):
    target = tmp_path / "spoke"
    subprocess.run(["git", "init", "-q", str(target)], check=True)
    hooks = target / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    (hooks / "pre-commit").write_text(body)
    return target, hooks


# The skip/force paths themselves are covered by TestHooksReinstall in
# test_pre_commit_hook.py (test_pinned_hook_is_skipped, test_force_overwrites_pinned).
# What those leave open is WHICH text counts as the marker: a regex that is too
# loose silently protects a hook nobody pinned, one that is too strict ignores a
# pin the user wrote.
@pytest.mark.parametrize("marker", [
    "# schist-hook-version: 2",                    # a real version, not the opt-out
    "  # schist-hook-version: pinned",            # indented: the marker is line-anchored
    "echo # schist-hook-version: pinned",         # mid-line, not a marker line
], ids=["other-version", "indented", "inside-a-command"])
def test_hooks_reinstall_only_a_real_pinned_marker_protects_a_hook(tmp_path, marker):
    from schist.sync import PRE_COMMIT_HOOK, hooks_reinstall

    target, hooks = _spoke_with_pre_commit(tmp_path, f"#!/bin/sh\n{marker}\necho custom\n")

    hooks_reinstall(MagicMock(force=False), str(target), str(tmp_path / "db.sqlite"))

    assert (hooks / "pre-commit").read_text() == PRE_COMMIT_HOOK


# ---------------------------------------------------------------------------
# sync-error sentinel recovery (#560)
# ---------------------------------------------------------------------------


class TestSyncErrorSentinelRecovery:
    """The MCP server writes .schist/last-sync-error on a failed background
    push and then REFUSES every vault write while it exists
    (blockWriteIfSyncDirty → SYNC_DIRTY). Before #560 only the MCP server
    cleared it, so a push that succeeded from any other process — a terminal
    `schist sync push`, or the out-of-band launchd watcher that exists
    precisely because a sandboxed MCP client cannot spawn/exec — left the
    vault write-blocked indefinitely. Recovery lived only in the component
    whose inability to push wrote the sentinel in the first place.
    """

    SENTINEL = ".schist/last-sync-error"

    def _sentinel(self, vault):
        return Path(vault) / self.SENTINEL

    def _write_sentinel(self, vault, text="2026-08-24T03:05:41.227Z retry push failed"):
        p = self._sentinel(vault)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text + "\n")
        return p

    @patch("schist.sync.git_ops.push", return_value=(True, ""))
    @patch("schist.sync.git_ops.has_unpushed_commits", return_value=True)
    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=False)
    def test_successful_push_clears_sentinel(self, _changes, _unpushed, _push,
                                             tmp_path, capsys):
        vault = _make_spoke(tmp_path)
        self._write_sentinel(vault)
        from schist.sync import sync_push

        sync_push(MagicMock(), vault, "db.sqlite")

        assert not self._sentinel(vault).exists()
        out = capsys.readouterr().out
        assert "Pushed to hub" in out
        assert "Cleared sync-error sentinel" in out

    @patch("schist.sync.git_ops.has_unpushed_commits", return_value=False)
    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=False)
    def test_already_level_with_hub_clears_stale_sentinel(self, _changes, _unpushed,
                                                          tmp_path, capsys):
        """The exact shape the deadlock took: the launchd watcher landed the
        commits out of band, then every later `sync push` no-op'd at
        "Nothing to push" and left the vault write-blocked."""
        vault = _make_spoke(tmp_path)
        self._write_sentinel(vault)
        from schist.sync import sync_push

        sync_push(MagicMock(), vault, "db.sqlite")

        assert not self._sentinel(vault).exists()
        out = capsys.readouterr().out
        assert "Nothing to push" in out
        assert "Cleared stale sync-error sentinel" in out

    @patch("schist.sync.git_ops.push", return_value=(False, "Connection closed"))
    @patch("schist.sync.git_ops.has_unpushed_commits", return_value=True)
    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=False)
    def test_failed_push_leaves_sentinel_in_place(self, _changes, _unpushed, _push,
                                                 tmp_path):
        """Clearing on failure would be strictly worse than never clearing:
        the write gate would open while the spoke is still diverged."""
        vault = _make_spoke(tmp_path)
        self._write_sentinel(vault)
        from schist.sync import sync_push

        with pytest.raises(SystemExit):
            sync_push(MagicMock(), vault, "db.sqlite")

        assert self._sentinel(vault).exists()

    @patch("schist.sync.git_ops.has_unpushed_commits", return_value=True)
    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=False)
    def test_sentinel_written_during_push_is_not_destroyed(self, _changes, _unpushed,
                                                           tmp_path):
        """A concurrent MCP push can fail WHILE this one succeeds. Clearing
        unconditionally would delete a report of a genuinely new failure and
        open the write gate on a diverged spoke. Mirrors
        clearSyncErrorIfUnchanged's mtime guard in tools.ts."""
        vault = _make_spoke(tmp_path)
        self._write_sentinel(vault, "2026-08-24T03:05:41.227Z old failure")
        from schist.sync import sync_push

        def _push_then_new_failure(_vault):
            # Another process records a fresh failure mid-push. Bump mtime
            # explicitly: the write can land inside the same filesystem
            # timestamp tick, which would make the guard pass for the wrong
            # reason and hide a real regression.
            p = self._sentinel(vault)
            p.write_text("2026-08-24T03:06:00.000Z NEW failure\n")
            st = p.stat()
            os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
            return (True, "")

        with patch("schist.sync.git_ops.push", side_effect=_push_then_new_failure):
            sync_push(MagicMock(), vault, "db.sqlite")

        assert self._sentinel(vault).exists()
        assert "NEW failure" in self._sentinel(vault).read_text()

    @patch("schist.sync.git_ops.push", return_value=(True, ""))
    @patch("schist.sync.git_ops.has_unpushed_commits", return_value=True)
    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=False)
    def test_absent_sentinel_is_not_an_error(self, _changes, _unpushed, _push,
                                            tmp_path, capsys):
        vault = _make_spoke(tmp_path)
        from schist.sync import sync_push

        sync_push(MagicMock(), vault, "db.sqlite")

        out = capsys.readouterr().out
        assert "Pushed to hub" in out
        assert "Cleared" not in out


class TestPullTransportClassification:
    """#567: `schist sync pull` could not report an unreachable hub.

    subprocess.run DISCARDS the child's captured output on TimeoutExpired, and
    ssh's default connect timeout on macOS (~75s, the TCP SYN retry budget) is
    LONGER than pull's 60s cap — so on a down VPN the wrapper killed the only
    process that knew the answer and printed a bare "Pull timed out after
    60s". sync_pull had no network branch at all, so the launchd daily-health
    classifier had to guess from that string and defaulted to "probably a
    rebase conflict" — writing a write-blocking sentinel that sent the user
    hunting a conflict that never existed (observed 2026-08-24T13:02Z).
    """

    def test_timeout_message_carries_the_producer_owned_marker(self):
        from schist import git_ops
        assert git_ops.PULL_NO_RESPONSE_PREFIX.startswith("Pull timed out")

    def test_pull_timeout_preserves_the_childs_partial_output(self, tmp_path, monkeypatch):
        """The evidence subprocess.run throws away is the whole diagnosis."""
        from schist import git_ops

        def fake_run(cmd, **kw):
            if cmd[:2] == ["git", "pull"]:
                raise subprocess.TimeoutExpired(
                    cmd, 60, output="",
                    stderr="ssh: connect to host 192.0.2.1 port 22: Operation timed out\n")
            return MagicMock(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(git_ops, "current_branch", lambda _p: "main")
        monkeypatch.setattr(subprocess, "run", fake_run)
        ok, output = git_ops.pull_rebase(str(tmp_path))
        assert ok is False
        assert output.startswith(git_ops.PULL_NO_RESPONSE_PREFIX)
        assert "connect to host 192.0.2.1 port 22" in output

    def test_partial_output_handles_bytes_and_none(self):
        from schist.git_ops import _partial_output
        assert _partial_output(subprocess.TimeoutExpired("c", 1)) == ""
        e = subprocess.TimeoutExpired("c", 1, output=b" out ", stderr=b" err ")
        assert _partial_output(e) == "out\nerr"

    @patch("schist.sync._rebuild_index")
    def test_unreachable_hub_says_unreachable_not_pull_failed(
            self, _rebuild, tmp_path, capsys, monkeypatch):
        from schist import git_ops
        from schist.sync import sync_pull

        vault = _make_spoke(tmp_path)
        monkeypatch.setattr(
            git_ops, "rebase_onto_fetched",
            lambda _p, **k: (False, f"{git_ops.PULL_NO_RESPONSE_PREFIX} (hub unreachable, "
                               "VPN down, or a stalled transport); no changes were applied."))
        with pytest.raises(SystemExit):
            sync_pull(MagicMock(), vault, "db.sqlite")
        err = capsys.readouterr().err
        assert "Hub unreachable" in err
        assert "pull failed" not in err

    @patch("schist.sync._rebuild_index")
    def test_a_real_conflict_is_never_reported_as_unreachable(
            self, _rebuild, tmp_path, capsys, monkeypatch):
        """A CONFLICT in a vault file called
        "...port-forwarding-timed-connection.md" must never be reported as a
        dead network.

        This filename used to satisfy every network marker on its own — bare
        "connection", bare "timed out", and a lone word-bounded \\bport\\b — so
        the conflict-first ordering was the ONLY thing preventing the wrong
        diagnosis. #584 narrowed the markers to real transport phrasings, so
        the classifier is no longer steerable by vault content and the
        precondition below now asserts the opposite. Both halves are kept: the
        classifier must reject it, AND the ordering must still route it to the
        conflict branch."""
        from schist import git_ops
        from schist.sync import sync_pull

        vault = _make_spoke(tmp_path)
        conflicty = ("CONFLICT (content): Merge conflict in "
                     "notes/2026-08-24-port-forwarding-timed-connection.md")
        # No longer steerable: vault content cannot reach the network branch.
        from schist.sync import _is_network_error
        assert _is_network_error(conflicty) is False
        monkeypatch.setattr(git_ops, "rebase_onto_fetched", lambda _p, **k: (False, conflicty))
        with pytest.raises(SystemExit):
            sync_pull(MagicMock(), vault, "db.sqlite")
        out = capsys.readouterr()
        assert "Hub unreachable" not in (out.err + out.out)


class TestPullFailureBranchOrdering:
    """#571: the three classification tests in sync_pull are not interchangeable.

    pull_rebase aborts the rebase before returning, so after a timeout there is
    no conflict left to resolve. #567 began attaching the child's partial
    output to the timeout message, and if the pull reached a conflict before
    it hung, that text now contains "CONFLICT" — so testing conflict first
    printed the full INSPECT / MANUAL REBASE / RE-CLONE guide for a tree that
    had already been restored. Safe by accident before #567 only because the
    timeout message carried no content.
    """

    def _pull_returns(self, monkeypatch, output):
        from schist import git_ops
        monkeypatch.setattr(git_ops, "rebase_onto_fetched", lambda _p, **k: (False, output))

    def _run(self, tmp_path, capsys):
        from schist.sync import sync_pull
        vault = _make_spoke(tmp_path)
        with patch("schist.sync._rebuild_index"), pytest.raises(SystemExit):
            sync_pull(MagicMock(), vault, "db.sqlite")
        return capsys.readouterr()

    def test_timeout_carrying_conflict_text_is_reported_as_unreachable(
            self, tmp_path, capsys, monkeypatch):
        from schist import git_ops
        self._pull_returns(monkeypatch, (
            f"{git_ops.PULL_NO_RESPONSE_PREFIX} (hub unreachable, VPN down, or a "
            "stalled transport); no changes were applied.\n"
            "CONFLICT (content): Merge conflict in research/note.md"))
        out = self._run(tmp_path, capsys)
        combined = out.out + out.err
        assert "Hub unreachable" in combined
        # The recovery guide would tell the user to resolve conflicts in a tree
        # pull_rebase already aborted.
        assert "RE-CLONE" not in combined
        assert "MANUAL REBASE" not in combined

    def test_a_conflict_without_a_timeout_still_gets_the_recovery_guide(
            self, tmp_path, capsys, monkeypatch):
        """The other direction — moving the marker test to the front must not
        swallow real conflicts, which are the case the guide exists for."""
        self._pull_returns(
            monkeypatch,
            "CONFLICT (content): Merge conflict in research/note.md")
        out = self._run(tmp_path, capsys)
        combined = out.out + out.err
        assert "RE-CLONE" in combined
        assert "Hub unreachable" not in combined

    def test_a_conflict_whose_filename_trips_every_network_marker_is_still_a_conflict(
            self, tmp_path, capsys, monkeypatch):
        """This filename used to satisfy all three loose markers (bare
        "connection", bare "timed out", word-bounded \\bport\\b), leaving the
        conflict-before-network ordering as the only defence — pinned here
        because #571 reordered the branch above it. #584 fixed the rule rather
        than relying on the ordering, so the classifier now rejects the
        filename outright; the ordering assertion below stays as defence in
        depth."""
        from schist.sync import _is_network_error
        output = ("CONFLICT (content): Merge conflict in "
                  "notes/2026-08-24-port-forwarding-timed-connection.md")
        assert _is_network_error(output) is False
        self._pull_returns(monkeypatch, output)
        out = self._run(tmp_path, capsys)
        assert "Hub unreachable" not in (out.out + out.err)

    def test_shell_refusal_reports_hub_rejection_not_a_generic_pull_failure(
            self, tmp_path, capsys, monkeypatch):
        """#599: a #511 forced-command refusal happens at the SSH layer
        before git-upload-pack starts, so it is equally reachable from a pull
        as from a push (#597). Before the fix this matched no branch — not
        PULL_NO_RESPONSE_PREFIX, not "CONFLICT", not _is_network_error (git's
        generic "Could not read from remote repository" is in none of the
        transport markers) — and fell through to "Error: pull failed",
        telling the user to suspect a local rebase problem for something only
        a hub-side authorized_keys fix resolves."""
        self._pull_returns(monkeypatch, (
            "schist-shell: key for 'dragonfly' is confined to repository "
            "'/home/eleven/git/schist-vault.git' — access to "
            "'/home/eleven/git/other.git' denied.\n"
            "fatal: Could not read from remote repository."))
        err = self._run(tmp_path, capsys).err
        assert "Hub refused connection" in err
        assert "pull failed" not in err.lower()

    def test_abort_failure_does_not_claim_the_tree_is_untouched(
            self, tmp_path, capsys, monkeypatch):
        """Found reviewing the #571 fix itself. BOTH timeout returns open with
        PULL_NO_RESPONSE_PREFIX, but only one of them managed to abort the
        rebase. When the abort also timed out the tree may be mid-rebase with
        commits partly applied, so "no changes pulled" is an unestablished
        assertion — the exact thing this branch exists to remove."""
        from schist import git_ops
        self._pull_returns(monkeypatch, (
            f"{git_ops.PULL_NO_RESPONSE_PREFIX} "
            f"({git_ops.PULL_ABORT_FAILED_MARKER}; rerun sync to clean up)"))
        err = self._run(tmp_path, capsys).err
        assert "Hub unreachable" in err
        assert "no changes pulled" not in err
        assert "may be mid-rebase" in err

    def test_a_clean_abort_does_still_claim_the_tree_is_untouched(
            self, tmp_path, capsys, monkeypatch):
        """The other direction — the common case must keep its stronger, and
        true, statement, or the fix just makes every timeout vague."""
        from schist import git_ops
        self._pull_returns(monkeypatch, (
            f"{git_ops.PULL_NO_RESPONSE_PREFIX} (hub unreachable, VPN down, or a "
            "stalled transport); no changes were applied."))
        err = self._run(tmp_path, capsys).err
        assert "no changes pulled" in err
        assert "mid-rebase" not in err

    def test_a_conflict_whose_abort_failed_does_not_claim_state_unchanged(
            self, tmp_path, capsys, monkeypatch):
        """#613, and the same defect as the pair above one branch over.

        #571 taught the PULL_NO_RESPONSE_PREFIX branch to read the abort
        marker and left the conflict branch asserting a clean abort
        unconditionally. But `pull_rebase` runs the same bounded
        `rebase --abort` on its ordinary `returncode != 0` path, appends the
        same marker when that stalls, and returns git's own output — which
        does NOT start with the timeout prefix, so it lands on the conflict
        branch. The fixture therefore omits the prefix deliberately: with it,
        the branch above would handle the input and this test would pass
        without the fix.
        """
        from schist import git_ops
        output = ("CONFLICT (content): Merge conflict in research/note.md\n"
                  f"({git_ops.PULL_ABORT_FAILED_MARKER} after 30s; "
                  "rerun sync to clean up)")
        assert not output.startswith(git_ops.PULL_NO_RESPONSE_PREFIX)
        self._pull_returns(monkeypatch, output)
        err = self._run(tmp_path, capsys).err

        # The false reassurance itself.
        assert "Local state is unchanged" not in err
        assert "NOT guaranteed unchanged" in err
        assert "may be mid-rebase" in err
        # Still a conflict, and the hub answered — this must not be rerouted
        # to the unreachable branch, which has no recovery procedure.
        assert "Hub unreachable" not in err
        assert "RE-CLONE" in err
        # Option 2 aborts with "rebase in progress" while one is in progress,
        # so the block has to lead with clearing it (lens: does the remedy
        # work in the state that triggers it?).
        assert "rebase --abort" in err

    def test_a_conflict_with_a_clean_abort_keeps_the_stronger_claim(
            self, tmp_path, capsys, monkeypatch):
        """The other direction. An ordinary conflict — the overwhelmingly
        common case — must keep the true, stronger statement, or the fix just
        makes every conflict sound dangerous and buries the real one."""
        self._pull_returns(
            monkeypatch,
            "CONFLICT (content): Merge conflict in research/note.md")
        err = self._run(tmp_path, capsys).err
        assert "Local state is unchanged" in err
        assert "mid-rebase" not in err
        assert "NOT guaranteed" not in err
        assert "RE-CLONE" in err

    def test_a_plain_transport_error_still_reports_unreachable(
            self, tmp_path, capsys, monkeypatch):
        """Third branch: no marker, no conflict, but a real ssh failure."""
        self._pull_returns(
            monkeypatch,
            "ssh: connect to host pi port 22: Operation timed out")
        assert "Hub unreachable" in self._run(tmp_path, capsys).err

    def test_an_unclassified_failure_still_reaches_the_generic_message(
            self, tmp_path, capsys, monkeypatch):
        self._pull_returns(monkeypatch, "error: cannot rebase: You have unstaged changes.")
        err = self._run(tmp_path, capsys).err
        assert "Error: pull failed" in err
        assert "Hub unreachable" not in err


_REAL_TRANSPORT_FAILURES = [
    ("fatal: unable to access 'https://pi.local/vault.git/': "
     "Could not resolve host: pi.local"),
    ("ssh: connect to host pi.local port 22: Connection refused\n"
     "fatal: Could not read from remote repository."),
    "ssh: connect to host pi.local port 22: Operation timed out",
    ("fatal: unable to access 'https://pi.local/vault.git/': "
     "Failed to connect to pi.local port 443: No route to host"),
    ("ssh: Could not resolve hostname schist-hub: "
     "Temporary failure in name resolution"),
    ("fatal: unable to access 'https://pi/v.git/': "
     "Recv failure: Connection reset by peer"),
    "ssh: connect to host pi port 22: Network is unreachable",
    ("Connection closed by remote host\n"
     "fatal: Could not read from remote repository."),
]

_NOT_TRANSPORT_FAILURES = [
    # An HTTP auth/permission answer. git stamps its generic "unable to
    # access" wrapper on 401/403/404 exactly as on a dead socket, which is why
    # that marker was dropped rather than narrowed.
    ("fatal: unable to access 'https://pi.local/vault.git/': "
     "The requested URL returned error: 403"),
    # The issue's own scenarios: application-level failures that merely
    # contain the word "connection" or "timed out".
    "Error: repository connection rejected (authentication required)",
    "connection to jump host blocked by security policy",
    "request timed out after 30s",
    # Vault CONTENT must never be able to reach the network branch.
    ("CONFLICT (content): Merge conflict in "
     "notes/2026-08-24-port-forwarding-timed-connection.md"),
    "CONFLICT (content): Merge conflict in notes/port-22-notes.md",
    # #321: `fatal:` alone is not network evidence.
    "fatal: invalid refspec ''",
    "remote: REJECTED: push contains out-of-scope writes",
]


class TestNetworkMarkerPrecision:
    """#584 — `_is_network_error` keyed on a bare "connection", a bare
    "timed out" and a lone word-bounded \\bport\\b, any one of which was
    sufficient. e6a1a36 called that looseness "tracked separately" and relied
    on sync_pull's branch ORDERING to contain it; sync_push has no such
    ordering, so an application-level auth failure whose stderr merely
    contains "connection" was reported as "Hub unreachable".

    These two parametrized sets are the contract in both directions. The
    second set is the point of the change; the first set is what must not be
    sacrificed to get it, and is the half a narrowing fix silently breaks.
    """

    @pytest.mark.parametrize("stderr", _REAL_TRANSPORT_FAILURES)
    def test_real_transport_failures_still_classify_as_network(self, stderr):
        """The half that a narrowing fix breaks. Every string here classified
        as network BEFORE #584 and must still do so after."""
        from schist.sync import _is_network_error

        assert _is_network_error(stderr) is True

    @pytest.mark.parametrize("stderr", _NOT_TRANSPORT_FAILURES)
    def test_application_and_content_strings_are_not_network(self, stderr):
        from schist.sync import _is_network_error

        assert _is_network_error(stderr) is False

    def test_our_own_timeout_banners_stay_on_the_unreachable_side(self):
        """A wrapper timeout carries no transport evidence — the cap killed the
        child before it could explain, and on a down VPN ssh's own connect
        timeout outlives ours (#567). It still means we got NO ANSWER, which is
        the unreachable side of the sync-gating axis. Before #584 these landed
        there by accident, on the bare "timed out" substring; now they are
        matched on the producer's own token at line start."""
        from schist import git_ops
        from schist.sync import _is_network_error

        assert _is_network_error(
            f"{git_ops.PUSH_NO_RESPONSE_PREFIX} 60s") is True
        assert _is_network_error(
            f"{git_ops.PULL_NO_RESPONSE_PREFIX} (hub unreachable, VPN down, "
            "or a stalled transport); no changes were applied.") is True

    def test_the_banner_is_matched_at_line_start_not_as_a_substring(self):
        """The anchor is what makes it unspoofable: the same words embedded in
        vault content must not classify."""
        from schist import git_ops
        from schist.sync import _is_network_error

        embedded = ("CONFLICT (content): Merge conflict in "
                    f"notes/{git_ops.PUSH_NO_RESPONSE_PREFIX} 60s.md")
        assert _is_network_error(embedded) is False

    @patch("schist.sync.git_ops.push", return_value=(
        False, f"{git_ops_mod.PUSH_NO_RESPONSE_PREFIX} "
               f"{git_ops_mod.PUSH_TIMEOUT}s"))
    @patch("schist.sync.git_ops.has_unpushed_commits", return_value=True)
    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=False)
    def test_push_timeout_is_reported_as_unreachable(
            self, _changes, _unpushed, _push, tmp_path, capsys):
        """#607: the timeout path had only a unit assertion on
        `_is_network_error`, never a command-level one.

        The two siblings below both check the CONSEQUENCE — what sync_push
        actually prints — while the timeout case checked only the predicate.
        A refactor that routed the timeout separately (a dedicated
        `_is_push_timeout` branch, say, the way MCP reads outcome.timedOut
        instead of text) would have broken the message with nothing failing.
        """
        from schist.sync import sync_push

        vault = _make_spoke(tmp_path)
        with pytest.raises(SystemExit):
            sync_push(MagicMock(), vault, "db.sqlite")
        err = capsys.readouterr().err
        assert "Hub unreachable" in err
        assert "changes saved locally" in err.lower()

    @patch("schist.sync.git_ops.push", return_value=(
        False, "connection to jump host blocked by security policy"))
    @patch("schist.sync.git_ops.has_unpushed_commits", return_value=True)
    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=False)
    def test_push_auth_failure_is_not_reported_as_unreachable(
            self, _changes, _unpushed, _push, tmp_path, capsys):
        """The consequence at the command level. sync_push has no CONFLICT
        guard ahead of the network test, so unlike sync_pull there was no
        ordering containing the loose markers here at all: the bare
        "connection" marker alone told a user with an SSH-policy problem to go
        check their network.

        The fixture carries no `! [rejected]` git output on purpose: the
        non-fast-forward classifier is tested FIRST and would mask what this
        test is measuring. It is anchored now (`_NON_FAST_FORWARD_RE`), so an
        incidental "rejected" in the surrounding text no longer reaches it —
        the bare-substring looseness this comment used to describe as an open
        defect was #593, fixed by #595 and no longer present in sync_push
        (#615)."""
        from schist.sync import sync_push

        vault = _make_spoke(tmp_path)
        with pytest.raises(SystemExit):
            sync_push(MagicMock(), vault, "db.sqlite")
        err = capsys.readouterr().err
        assert "unreachable" not in err.lower()
        assert "Push failed" in err
        assert "blocked by security policy" in err

    @patch("schist.sync.git_ops.push", return_value=(
        False, "ssh: connect to host pi port 22: Connection refused"))
    @patch("schist.sync.git_ops.has_unpushed_commits", return_value=True)
    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=False)
    def test_push_transport_failure_is_still_reported_as_unreachable(
            self, _changes, _unpushed, _push, tmp_path, capsys):
        """The other half at the command level: a genuine dead socket must
        still get the "saved locally" message, not a bare "Push failed"."""
        from schist.sync import sync_push

        vault = _make_spoke(tmp_path)
        with pytest.raises(SystemExit):
            sync_push(MagicMock(), vault, "db.sqlite")
        err = capsys.readouterr().err
        assert "Hub unreachable" in err


# ---------------------------------------------------------------------------
# Push refusal: hub ACL rejection vs. plain non-fast-forward (#593)
# ---------------------------------------------------------------------------


def _git(*args: str, cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    """Run git, and by default REFUSE to continue if it failed.

    The unchecked version of this helper produced a vacuous test: the "ahead"
    clone's branch was not named `main`, so `push origin main` failed silently,
    the hub never advanced, and the push the test was built to have refused
    succeeded instead. A live-binary fixture that swallows exit codes tests
    nothing (#167).
    """
    result = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True,
    )
    if check and result.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed in {cwd}: "
            f"{result.stdout}{result.stderr}"
        )
    return result


def _live_push_failure(
    tmp_path: Path, *, hook: str | None, offending_path: str = "g.md",
) -> str:
    """Drive a REAL `git push` into a refusal and return its combined output.

    Every hub-refusal classification test we have is a hand-written stub
    (#541), so the one external contract the taxonomy rests on — git's own
    wording — has never actually been pinned to a running git. These two
    cases are the ones whose remedies are opposite, so they are the ones
    worth paying a live binary for.

    `hook=None` produces a plain non-fast-forward (the hub has a commit we
    do not). A `hook` body installs a pre-receive that declines the push,
    producing git's `! [remote rejected]` wording instead.
    """
    tmp_path.mkdir(parents=True, exist_ok=True)
    hub = tmp_path / "hub.git"
    _git("init", "--bare", "-q", "-b", "main", str(hub), cwd=tmp_path)

    def clone(name: str) -> Path:
        path = tmp_path / name
        _git("clone", "-q", str(hub), str(path), cwd=tmp_path)
        _git("config", "user.email", "t@example.invalid", cwd=path)
        _git("config", "user.name", "t", cwd=path)
        _git("checkout", "-qB", "main", cwd=path)
        return path

    ahead = clone("ahead")
    (ahead / "f.md").write_text("one\n")
    _git("add", "f.md", cwd=ahead)
    _git("commit", "-qm", "one", cwd=ahead)
    _git("push", "-q", "origin", "main", cwd=ahead)

    spoke = clone("spoke")
    _git("fetch", "-q", "origin", cwd=spoke)
    _git("checkout", "-qB", "main", "origin/main", cwd=spoke)

    if hook is None:
        # Put a commit on the hub that the spoke does not have.
        (ahead / "f.md").write_text("two\n")
        _git("commit", "-qam", "two", cwd=ahead)
        _git("push", "-q", "origin", "main", cwd=ahead)
        # The whole point of the fixture: the spoke must now be BEHIND.
        behind = _git("rev-list", "--count", "main..origin/main", cwd=spoke,
                      check=False)
        _git("fetch", "-q", "origin", cwd=spoke)
        assert _git("rev-list", "--count", "main..origin/main",
                    cwd=spoke).stdout.strip() == "1", (
            f"fixture did not put the hub ahead (saw {behind.stdout!r})")
    else:
        hook_path = hub / "hooks" / "pre-receive"
        hook_path.write_text(hook)
        hook_path.chmod(0o755)
        _git("fetch", "-q", "origin", cwd=spoke)
        _git("rebase", "-q", "origin/main", cwd=spoke)

    target = spoke / offending_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("local work\n")
    _git("add", "--", offending_path, cwd=spoke)
    _git("commit", "-qm", "local", cwd=spoke)

    result = _git("push", "origin", "main", cwd=spoke, check=False)
    assert result.returncode != 0, (
        f"push was supposed to be refused: {result.stdout}{result.stderr}")
    return result.stdout + result.stderr


def _acl_hook(offending_path: str = "g.md") -> str:
    """A pre-receive that refuses the push the way the real hub does.

    `format_rejection` (pre_receive.py) echoes the offending FILEPATH verbatim
    into the message, and git relays every line of it prefixed with `remote: `.
    That is how vault-controlled text reaches the push classifier, so the
    fixture has to reproduce it — a hook that prints only fixed strings cannot
    exercise the steering the classifier has to survive.
    """
    return (
        "#!/bin/sh\n"
        "echo 'REJECTED: push contains out-of-scope writes' >&2\n"
        "echo 'Identity: cluster-mario' >&2\n"
        "echo '' >&2\n"
        "echo 'Violations:' >&2\n"
        f"echo '  - {offending_path} (scope: research/mario)' >&2\n"
        "echo '' >&2\n"
        "echo 'Check vault.yaml access rules for your identity.' >&2\n"
        "exit 1\n"
    )


_ACL_HOOK = _acl_hook()


class TestPushRefusalIsNotAllOneThing:
    """#593 — `sync_push` keyed the hub-ACL branch on a bare "rejected"
    substring, unchanged since #10. git's ordinary non-fast-forward output
    contains `! [rejected]` and says "rejected" again in its hint text, so a
    clone that was merely behind was reported as `Push rejected by hub:`.

    The two failures have OPPOSITE remedies: a non-fast-forward is fixed on
    the spoke with `schist sync pull`; an ACL rejection needs a scope grant
    on the hub and cannot be resolved from the spoke at all.
    """

    def test_live_non_fast_forward_is_not_read_as_acl(self, tmp_path):
        """The regression itself, against a real git."""
        from schist.sync import _is_acl_rejection, _is_non_fast_forward

        output = _live_push_failure(tmp_path, hook=None)

        assert "rejected" in output, "test would be vacuous without git's wording"
        assert _is_non_fast_forward(output) is True
        assert _is_acl_rejection(output) is False

    def test_live_hub_rejection_is_not_read_as_non_fast_forward(self, tmp_path):
        from schist.sync import _is_acl_rejection, _is_non_fast_forward

        output = _live_push_failure(tmp_path, hook=_ACL_HOOK)

        assert _is_acl_rejection(output) is True
        assert _is_non_fast_forward(output) is False

    def test_live_outputs_land_on_different_branches(self, tmp_path):
        """The assertion that actually pins them APART. Nothing in the suite
        did this before, so a classifier that merged the two branches passed.
        """
        from schist.sync import _is_acl_rejection, _is_non_fast_forward

        def classify(output: str) -> str:
            if _is_acl_rejection(output):
                return "acl"
            if _is_non_fast_forward(output):
                return "behind"
            return "other"

        non_ff = classify(_live_push_failure(tmp_path / "a", hook=None))
        acl = classify(_live_push_failure(tmp_path / "b", hook=_ACL_HOOK))

        assert (non_ff, acl) == ("behind", "acl")

    @pytest.mark.parametrize("filename", [
        "notes/updates were rejected.md",
        "notes/(fetch first).md",
        "notes/(non-fast-forward).md",
    ])
    def test_a_filename_cannot_steer_an_acl_refusal_into_the_pull_branch(
            self, tmp_path, filename):
        """The regression this fix first SHIPPED, caught in review.

        The hub echoes the offending filepath into its rejection, so a note
        named after git's own non-fast-forward wording made a genuine ACL
        refusal match the free-floating tokens — and because the
        non-fast-forward branch is tested first, it sent the user to
        `schist sync pull` for something only a scope grant fixes. A steerable
        substring that OPENS a gate is the worse direction of the very defect
        this commit removes.

        git prefixes remote output with `remote: `, so anchoring on a line
        that BEGINS with `!` or `hint:` is what makes this unforgeable.
        """
        from schist.sync import _is_acl_rejection, _is_non_fast_forward

        output = _live_push_failure(
            tmp_path, hook=_acl_hook(filename), offending_path=filename)

        assert filename in output, "fixture must actually echo the filename"
        assert _is_acl_rejection(output) is True
        assert _is_non_fast_forward(output) is False

    @pytest.mark.parametrize("stderr", [
        # Every other verdict the hub's pre-receive can write must keep
        # reaching the ACL branch — narrowing must not drop these (#584's
        # lesson: a loose matcher can be load-bearing for an unenumerated case).
        "remote: REJECTED: rate limit exceeded (writes: 61/60)\n"
        "remote: Retry after 42s\n"
        " ! [remote rejected] main -> main (pre-receive hook declined)",
        "remote: REJECTED: unknown identity 'dragonfly'\n"
        " ! [remote rejected] main -> main (pre-receive hook declined)",
        "remote: REJECTED: this hub requires SSH-key-pinned identities\n"
        " ! [remote rejected] main -> main (pre-receive hook declined)",
        "remote: REJECTED: cannot determine push identity\n"
        " ! [remote rejected] main -> main (pre-receive hook declined)",
        "remote: REJECTED: failed to load vault.yaml: bad yaml\n"
        " ! [remote rejected] main -> main (pre-receive hook declined)",
    ])
    def test_every_hub_verdict_still_reaches_the_acl_branch(self, stderr):
        from schist.sync import _is_acl_rejection

        assert _is_acl_rejection(stderr) is True

    @pytest.mark.parametrize("stderr", [
        # Local git text that merely CONTAINS the word. `remote:` at line
        # start is git's own marking of text that came back over the wire,
        # so nothing local can forge the ACL branch (#535/#537).
        "error: cannot lock ref 'refs/heads/rejected-remote'",
        "Auto-merging notes/why-my-push-was-rejected.md",
        "fatal: invalid refspec ''",
        "hint: see 'remote rejected' in git-push(1) for details",
    ])
    def test_local_text_mentioning_rejection_reaches_neither_branch(self, stderr):
        from schist.sync import _is_acl_rejection, _is_non_fast_forward

        assert _is_acl_rejection(stderr) is False
        assert _is_non_fast_forward(stderr) is False

    @patch("schist.sync.git_ops.has_unpushed_commits", return_value=True)
    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=False)
    def test_non_fast_forward_names_pull_not_the_hub(
            self, _changes, _unpushed, tmp_path, capsys):
        """Command level: the header a user actually acts on."""
        from schist.sync import PUSH_DIVERGENCE_HEADER, sync_push

        output = _live_push_failure(tmp_path / "repo", hook=None)
        vault = _make_spoke(tmp_path)
        with patch("schist.sync.git_ops.push", return_value=(False, output)):
            with pytest.raises(SystemExit):
                sync_push(MagicMock(), vault, "db.sqlite")

        err = capsys.readouterr().err
        case = next(c for c in _transport_parity_cases()
                    if c["name"] == "cli-owned-divergence-header")
        assert case["input"].splitlines()[0] == PUSH_DIVERGENCE_HEADER
        assert err.startswith(case["input"])
        assert "rejected by hub" not in err.lower()
        assert "schist sync pull" in err
        assert output in err, "git's own stderr must still be shown"

    @patch("schist.sync.git_ops.has_unpushed_commits", return_value=True)
    @patch("schist.sync.git_ops.has_uncommitted_changes", return_value=False)
    def test_hub_rejection_still_names_the_hub(
            self, _changes, _unpushed, tmp_path, capsys):
        from schist.sync import sync_push

        output = _live_push_failure(tmp_path / "repo", hook=_ACL_HOOK)
        vault = _make_spoke(tmp_path)
        with patch("schist.sync.git_ops.push", return_value=(False, output)):
            with pytest.raises(SystemExit):
                sync_push(MagicMock(), vault, "db.sqlite")

        err = capsys.readouterr().err
        assert "Push rejected by hub" in err
        assert "schist sync pull" not in err


class TestAbortTimeoutSuffixDoesNotForgeATransportError:
    """#589 reported that the `rebase --abort also timed out` suffix
    git_ops appends to a NON-timeout pull failure injects "timed out" into
    the classifier and yields a false "Hub unreachable".

    That is no longer reachable: #584 replaced the bare "timed out" marker
    with "connection timed out"/"operation timed out", and the wrapper's own
    banners are matched by line-anchored prefix. These tests pin it, because
    nothing else does — the suffix is still appended, and re-adding any bare
    timeout marker would silently restore the misdiagnosis.
    """

    ABORT_SUFFIX = "\n(rebase --abort also timed out after 30s; rerun sync to clean up)"

    @pytest.mark.parametrize("pull_error", [
        "error: Your local changes to the following files would be "
        "overwritten by rebase:\n\tnotes/foo.md\n"
        "Please commit your changes or stash them before you rebase.",
        "error: cannot lock ref 'refs/heads/main': is at aaa but expected bbb",
        "fatal: bad object HEAD",
    ])
    def test_local_pull_failure_plus_stalled_abort_is_not_network(self, pull_error):
        from schist.sync import _is_network_error

        combined = pull_error + self.ABORT_SUFFIX

        assert "timed out" in combined.lower(), "suffix must still be present"
        assert _is_network_error(combined) is False

    def test_wrapper_timeout_with_stalled_abort_is_still_network(self):
        """The other half: a REAL pull timeout must stay on the unreachable
        side, and must still report the tree as uncertain."""
        from schist import git_ops
        from schist.sync import _is_network_error

        output = (f"{git_ops.PULL_NO_RESPONSE_PREFIX} "
                  "(rebase --abort also timed out; rerun sync to clean up)")

        assert _is_network_error(output) is True
        assert git_ops.PULL_ABORT_FAILED_MARKER in output


def test_pull_failure_branch_order_is_pinned_at_classifier_altitude() -> None:
    """#624: a timed-out pull may carry partial conflict output; timeout wins.

    A genuine conflict also wins over a simultaneous transport diagnostic.
    sync_pull calls this classifier, so these assertions pin its real branch.
    """
    from schist import git_ops
    from schist.sync import classify_pull_failure

    assert classify_pull_failure(
        git_ops.PULL_NO_RESPONSE_PREFIX + "\nCONFLICT (content): notes/a.md"
    ) == "timeout"
    assert classify_pull_failure(
        "CONFLICT (content): notes/a.md\nssh: connect to host hub port 22: Connection refused"
    ) == "conflict"
    assert classify_pull_failure(
        "schist-shell: key denied access to this repository\n"
        "ssh: connect to host hub port 22: Connection refused"
    ) == "shell-refusal"
    assert classify_pull_failure(
        "ssh: connect to host hub port 22: Connection refused"
    ) == "network"
    assert classify_pull_failure("fatal: bad object HEAD") == "other"


def _transport_parity_cases() -> list[dict]:
    """The corpus shared with mcp-server/tests/transport-classification-parity."""
    fixture = (Path(__file__).resolve().parents[2]
               / "schema" / "transport-classification-parity.json")
    return json.loads(fixture.read_text(encoding="utf-8"))["cases"]


def test_transport_parity_fixture_is_nontrivial() -> None:
    """An emptied or mangled fixture must fail loudly, not collect as a single
    skipped test — parametrize over an empty list reports green."""
    cases = _transport_parity_cases()
    assert len(cases) >= 30
    assert sum(1 for c in cases if c["network"]) >= 15
    assert sum(1 for c in cases if not c["network"]) >= 10


@pytest.mark.parametrize("case", _transport_parity_cases(),
                         ids=lambda c: c["name"])
def test_is_network_error_matches_shared_parity_cases(case: dict) -> None:
    """`_is_network_error` and MCP's classifyPushFailure must agree on the same
    git stderr. The two vocabularies were hand-maintained and drifted in BOTH
    directions — seven phrasings the CLI knew were absent from MCP (#604), four
    MCP knew were absent here (#605/#606), and `unable to access` outlived its
    removal from this side (#594). CI structurally could not see it: `schema/`
    held eight parity fixtures and none covered this classifier.

    The fixture is the single source of truth, consumed here and by
    mcp-server/tests/transport-classification-parity.test.ts.
    """
    from schist.sync import _is_network_error

    assert _is_network_error(case["input"]) is case["network"], case["why"]


def test_every_network_marker_is_exercised_by_the_corpus() -> None:
    """The coverage half (#600).

    `"couldn't connect"`, `"send failure"` and `"empty reply from server"` sat
    in `_NETWORK_ERROR_MARKERS` with no case behind any of them, so a
    misspelling or a deletion would have failed nothing. Asserting a SUBSET
    rather than an intersection is the point: an intersection filter cannot
    detect absence, so an unexercised marker would pass vacuously.
    """
    from schist.sync import _NETWORK_ERROR_MARKERS

    transport_text = "\n".join(
        c["input"].lower() for c in _transport_parity_cases() if c["network"])
    unexercised = [m for m in _NETWORK_ERROR_MARKERS
                   if m not in transport_text]
    assert unexercised == [], (
        f"markers with no corpus case: {unexercised}. Add a real producer "
        "string to schema/transport-classification-parity.json.")


def test_every_network_marker_has_a_steering_negative() -> None:
    """The other half of coverage, and the one that matters more.

    Every marker is ordinary enough to be a FILENAME, and filenames reach the
    classifier. A marker with positive cases but no steer-* twin is one whose
    anchoring nobody has tested — which is how a bare `"recv failure"` shipped
    in #592 and stayed steerable until the shared corpus caught it.
    """
    from schist.sync import _NETWORK_ERROR_MARKERS

    steer_text = "\n".join(
        c["input"].lower() for c in _transport_parity_cases()
        if not c["network"] and c["name"].startswith("steer-"))
    missing = [m for m in _NETWORK_ERROR_MARKERS if m not in steer_text]
    assert missing == [], (
        f"markers with no steer-* negative: {missing}. Add a local failure "
        "that echoes a vault path containing the phrase.")


# ---------------------------------------------------------------------------
# The same corpus at the CLASSIFIER altitude, not the predicate's (#617)
# ---------------------------------------------------------------------------

# `mcp_class` is what MCP's whole classifyPushFailure must return; this is the
# CLI branch that has to correspond to it. Derived, not stored per case: an
# expectation duplicated into all 66 cases is free to drift from the class it
# exists to agree with, and the drift would look like data rather than a bug.
CLI_BRANCH_FOR_MCP_CLASS = {
    "non-fast-forward": "non-fast-forward",
    "acl-rejected": "acl",
    "transport": "network",
    "other": "other",
}


@pytest.mark.parametrize("case", [c for c in _transport_parity_cases()
                                  if c.get("cli_branch") in {"hub-transient", "hub-inspection"} and "cli_input" in c],
                         ids=lambda c: c["name"])
def test_sync_push_prints_what_the_mcp_server_classifies(case, tmp_path, capsys) -> None:
    """The MCP server classifies sync_push's stderr, so the corpus `input` for
    a CLI-wrapped case must be what sync_push really prints. An indented
    `Detail:` echo put the hub's ERROR line mid-line, where MCP read it as an
    ACL refusal."""
    from schist.sync import sync_push
    vault = _make_spoke(tmp_path)
    with patch("schist.sync.git_ops.push", return_value=(False, case["cli_input"])), \
         patch("schist.sync.git_ops.has_unpushed_commits", return_value=True), \
         patch("schist.sync.git_ops.has_uncommitted_changes", return_value=False):
        with pytest.raises(SystemExit):
            sync_push(MagicMock(), vault, "db.sqlite")
    assert case["input"] in capsys.readouterr().err


# The CLI branches that differ from CLI_BRANCH_FOR_MCP_CLASS for an asserted
# MCP class: the hub's own ERROR lines are transport to MCP, and the CLI says
# so in its own words.
CLI_BRANCH_OVERRIDES = {("transport", "hub-transient"), ("other", "hub-inspection")}


def test_cli_wrapped_cases_are_what_the_cli_prints() -> None:
    """A case whose `input` is the CLI's stderr must be exactly what sync_push
    prints for its `cli_input`, or the corpus tests a message nobody sends."""
    from schist.sync import HUB_TRANSIENT_HEADER
    wrapped = [c for c in _transport_parity_cases() if c.get("cli_branch") == "hub-transient"
               and "cli_input" in c]
    assert len(wrapped) >= 3
    for case in wrapped:
        assert case["input"] == f"{HUB_TRANSIENT_HEADER}\n{case['cli_input']}", case["name"]


def _expected_cli_branch(case: dict) -> str:
    """The branch this case pins, from `mcp_class` or an explicit override.

    `cli_branch` is required for a case that opts out of the MCP assertion
    (`mcp_class: null`); without it such a case would be asserted on neither
    side, which is the vacuous-pass shape #600 was about. A case may also
    give it beside `mcp_class` where the CLI takes a branch of its own for
    that class (the hub's ERROR lines are `transport` to MCP and
    `hub-transient` to the CLI).
    """
    if case.get("mcp_class") is None:
        return case["cli_branch"]
    if "cli_branch" in case:
        assert (case["mcp_class"], case["cli_branch"]) in CLI_BRANCH_OVERRIDES, (
            f"{case['name']}: cli_branch {case['cli_branch']!r} beside mcp_class "
            f"{case['mcp_class']!r} is not an allowed pair")
        return case["cli_branch"]
    branch = CLI_BRANCH_FOR_MCP_CLASS.get(case["mcp_class"])
    assert branch is not None, (
        f"mcp_class {case['mcp_class']!r} has no CLI branch mapping. "
        "Add its actual CLI branch, or set mcp_class to null and provide "
        "cli_branch in the shared corpus case."
    )
    return branch


def test_a_cli_branch_beside_mcp_class_must_be_an_allowed_pair() -> None:
    with pytest.raises(AssertionError, match="not an allowed pair"):
        _expected_cli_branch({"name": "x", "mcp_class": "acl-rejected", "cli_branch": "other"})
    assert _expected_cli_branch({"name": "x", "mcp_class": "transport",
                                 "cli_branch": "hub-transient"}) == "hub-transient"


@pytest.mark.parametrize("mcp_class", [
    "timeout", "spawn-failed", "rate-limited", "stale-git-state",
])
def test_mcp_only_class_without_cli_mapping_explains_the_gap(mcp_class: str) -> None:
    with pytest.raises(AssertionError, match="has no CLI branch mapping"):
        _expected_cli_branch({"mcp_class": mcp_class})


def test_every_parity_case_is_asserted_at_classifier_altitude() -> None:
    """No case may sit outside the branch assertion.

    The fixture pinned MCP's classifier against `mcp_class` but this side only
    against the bare `_is_network_error`, so the branch ORDER the CLI's
    correctness rests on was asserted nowhere here. A case whose `mcp_class`
    is null and which carries no `cli_branch` would silently restore that gap,
    so name the offenders rather than skipping them.
    """
    unasserted = [c["name"] for c in _transport_parity_cases()
                  if c.get("mcp_class") is None and "cli_branch" not in c]
    assert unasserted == [], (
        f"cases asserted on neither side: {unasserted}. A case with "
        "`mcp_class: null` must carry an explicit `cli_branch`.")


@pytest.mark.parametrize("case", _transport_parity_cases(),
                         ids=lambda c: c["name"])
def test_classify_push_failure_matches_shared_parity_cases(case: dict) -> None:
    """The ordering half of parity, which the predicate test cannot express.

    `_is_network_error` returns True for every one of the 18 order-* cases —
    the hub echoes the offending filepath onto a `remote:` line, and `remote`
    is a transport producer prefix — so a fixture that could only assert the
    predicate had no way to say "matches, and the verdict is still ACL". The
    issue proposing these cases assumed `network: false` would express it;
    that assertion fails today, because nothing consults the branch order.

    This is the assertion that does: a reordering of sync_push that put the
    network test ahead of the ACL test would turn a scope-grant problem into
    "Hub unreachable" and be caught here, on the same input MCP is checked on.
    """
    from schist.sync import classify_push_failure

    assert classify_push_failure(case.get("cli_input", case["input"])) == _expected_cli_branch(case), (
        case["why"])


def test_every_network_marker_has_an_ordering_twin() -> None:
    """The coverage half for the `remote:` producer prefix.

    `test_every_network_marker_has_a_steering_negative` covers the shape where
    a filename must NOT make a matcher fire. This covers the other shape: the
    hub relays the filename on a line a producer really did write, so the
    matcher DOES fire and only branch order saves the verdict. A marker added
    with a steer-* twin but no order-* twin leaves that vector untested, which
    is how #617 was filed in the first place.
    """
    from schist.sync import _NETWORK_ERROR_MARKERS

    order_text = "\n".join(
        c["input"].lower() for c in _transport_parity_cases()
        if c["name"].startswith("order-hub-acl-echoes-"))
    missing = [m for m in _NETWORK_ERROR_MARKERS if m not in order_text]
    assert missing == [], (
        f"markers with no order-* twin: {missing}. Add a hub ACL rejection "
        "that echoes a vault path containing the phrase.")


@patch("schist.sync.git_ops.push", return_value=(
    False,
    "remote: REJECTED: notes/broken pipe.md out of scope\n"
    " ! [remote rejected] main -> main (pre-receive hook declined)\n"))
@patch("schist.sync.git_ops.has_unpushed_commits", return_value=True)
@patch("schist.sync.git_ops.has_uncommitted_changes", return_value=False)
def test_hub_acl_echoing_a_transport_marker_still_names_the_hub(
        _changes, _unpushed, _push, tmp_path, capsys):
    """The consequence, at the command level.

    `classify_push_failure` is only worth asserting if `sync_push` still routes
    by it, so one case drives the real command: a genuine out-of-scope refusal
    carrying `notes/broken pipe.md` must print the hub header, never "Hub
    unreachable" — the wrong one sends the user to check their network for a
    problem only a scope grant fixes, and marks it retriable besides.
    """
    from schist.sync import sync_push

    vault = _make_spoke(tmp_path)
    with pytest.raises(SystemExit):
        sync_push(MagicMock(), vault, "db.sqlite")
    err = capsys.readouterr().err
    assert "Push rejected by hub" in err
    assert "unreachable" not in err.lower()
    assert "saved locally" not in err.lower()


def _fake_git_emitting_non_utf8(tmp_path: Path, monkeypatch) -> None:
    """Put a `git` on PATH that fails and writes bytes that are not UTF-8."""
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    git = bindir / "git"
    git.write_text(
        "#!/bin/sh\n"
        "printf '/vault/\\377\\376/.git\\n'\n"
        "printf 'fatal: bad path \\377\\376\\n' >&2\n"
        "exit 1\n"
    )
    git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")


def test_run_git_cleanup_tolerates_non_utf8_output(tmp_path, monkeypatch):
    """#689: git output that is not valid UTF-8 must not raise out of the
    cleanup helper — it runs on the way to sys.exit(1) and a decode
    traceback would replace the real sync error."""
    import schist.sync as sync

    _fake_git_emitting_non_utf8(tmp_path, monkeypatch)
    result = sync._run_git_cleanup(str(tmp_path), ["rebase", "--abort"])
    assert result.returncode == 1
    assert "bad path" in result.stderr


def test_rebase_sentinel_hint_survives_non_utf8_git_output(tmp_path, monkeypatch):
    """#689: the hint falls back to the generic message, not a traceback."""
    import schist.sync as sync

    _fake_git_emitting_non_utf8(tmp_path, monkeypatch)
    hint = sync._rebase_sentinel_hint(str(tmp_path))
    assert "git rev-parse --absolute-git-dir" in hint


def test_rebase_sentinel_hint_never_prints_rm_for_undecodable_path(tmp_path, monkeypatch):
    """#689: a rev-parse that succeeds with non-UTF-8 output must not yield an
    `rm -rf` of a lossily decoded (wrong) path."""
    import schist.sync as sync

    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    git = bindir / "git"
    git.write_text("#!/bin/sh\nprintf '/vault/\\377/.git\\n'\nexit 0\n")
    git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    hint = sync._rebase_sentinel_hint(str(tmp_path))
    assert "rm -rf" not in hint
    assert "git rev-parse --absolute-git-dir" in hint


def _real_spoke_with_origin(tmp_path: Path) -> str:
    """A real git vault with a bare origin and a spoke config — no stubs."""
    hub = tmp_path / "hub.git"
    subprocess.run(["git", "init", "-q", "--bare", str(hub)], check=True)
    vault = tmp_path / "vault"
    subprocess.run(["git", "clone", "-q", str(hub), str(vault)], check=True,
                   capture_output=True)
    for k, v in (("user.email", "t@example.com"), ("user.name", "t")):
        subprocess.run(["git", "config", k, v], cwd=vault, check=True)
    (vault / "research").mkdir()
    (vault / "research" / "seed.md").write_text("seed\n")
    subprocess.run(["git", "add", "."], cwd=vault, check=True)
    subprocess.run(["git", "commit", "-qm", "seed"], cwd=vault, check=True)
    subprocess.run(["git", "branch", "-M", "main"], cwd=vault, check=True)
    subprocess.run(["git", "push", "-q", "-u", "origin", "main"], cwd=vault,
                   check=True, capture_output=True)
    save_spoke_config(str(vault), SpokeConfig(
        hub=str(hub), identity="t", scope="research"))
    return str(vault)


# "a\nb.md", 'a"b.md', "a\\b.md" and a tab name are quoted by git even with
# core.quotePath=off, so they also pin the -z/NUL parse: a newline-split
# listing mangles them.
@pytest.mark.parametrize("name", ["café.md", "笔记.md", "a b.md", "a\nb.md",
                                  'a"b.md', "a\\b.md", "a\tb.md"])
def test_sync_push_commits_a_note_with_a_non_ascii_or_spaced_name(tmp_path, name):
    """#694: `git diff --cached --name-only` quotes a non-ASCII path
    (`"research/caf\\303\\251.md"`), and handing that string back to
    `git add --` fails with "pathspec did not match", leaving the note staged
    and never pushed."""
    import types

    import schist.sync as sync

    vault = _real_spoke_with_origin(tmp_path)
    (Path(vault) / "research" / name).write_text("hello\n")

    sync.sync_push(types.SimpleNamespace(force=False), vault, vault + "/.schist/schist.db")

    tracked = subprocess.run(["git", "ls-tree", "-r", "--name-only", "-z", "HEAD"],
                             cwd=vault, capture_output=True, check=True).stdout
    assert f"research/{name}".encode() in tracked.split(b"\0")
    hub_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=vault,
                              capture_output=True, text=True, check=True).stdout
    hub_main = subprocess.run(["git", "--git-dir", str(tmp_path / "hub.git"),
                               "rev-parse", "main"], capture_output=True,
                              text=True, check=True).stdout
    assert hub_head == hub_main


@pytest.mark.parametrize("also_add", [True, False], ids=["delete+add", "delete-only"])
def test_sync_push_commits_a_deleted_tracked_note(tmp_path, also_add):
    """#696: a staged deletion is no longer in the index or the working tree,
    so re-running `git add -- research/gone.md` fails with "pathspec did not
    match" and nothing is pushed. Everything is already staged by
    stage_scope_files; commit() must not stage it a second time."""
    import types

    import schist.sync as sync

    vault = _real_spoke_with_origin(tmp_path)
    gone = Path(vault) / "research" / "gone.md"
    gone.write_text("x\n")
    subprocess.run(["git", "add", "."], cwd=vault, check=True)
    subprocess.run(["git", "commit", "-qm", "add gone"], cwd=vault, check=True)
    subprocess.run(["git", "push", "-q", "origin", "main"], cwd=vault,
                   check=True, capture_output=True)
    gone.unlink()
    if also_add:
        (Path(vault) / "research" / "new.md").write_text("n\n")
    # Untracked and out of scope: a commit that re-adds with `git add .`
    # (what files=[] or files=None means) would sweep this in.
    (Path(vault) / "scratch.md").write_text("not for the hub\n")

    sync.sync_push(types.SimpleNamespace(force=False), vault, vault + "/.schist/schist.db")

    tree = subprocess.run(["git", "ls-tree", "-r", "--name-only", "HEAD"],
                          cwd=vault, capture_output=True, text=True, check=True).stdout.split()
    assert "research/gone.md" not in tree
    assert "scratch.md" not in tree
    assert ("research/new.md" in tree) is also_add
    local = subprocess.run(["git", "rev-parse", "HEAD"], cwd=vault,
                           capture_output=True, text=True, check=True).stdout
    hub = subprocess.run(["git", "--git-dir", str(tmp_path / "hub.git"), "rev-parse", "main"],
                         capture_output=True, text=True, check=True).stdout
    assert local == hub


def test_sync_push_refuses_a_staged_path_outside_scope_and_leaves_it_staged(tmp_path, capsys):
    """#696 review: with no re-add in commit(), a stray staged root deletion
    (vault.yaml) would land in a local commit the hub rejects on every later
    push. Refuse before committing, name the path, leave it staged."""
    import types

    import schist.sync as sync

    vault = _real_spoke_with_origin(tmp_path)
    root = Path(vault) / "vault.yaml"
    root.write_text("name: x\n")
    subprocess.run(["git", "add", "."], cwd=vault, check=True)
    subprocess.run(["git", "commit", "-qm", "root"], cwd=vault, check=True)
    subprocess.run(["git", "push", "-q", "origin", "main"], cwd=vault,
                   check=True, capture_output=True)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=vault, capture_output=True,
                          text=True, check=True).stdout
    subprocess.run(["git", "rm", "-q", "vault.yaml"], cwd=vault, check=True)
    (Path(vault) / "research" / "real.md").write_text("r\n")

    with pytest.raises(SystemExit) as exc:
        sync.sync_push(types.SimpleNamespace(force=False), vault, vault + "/.schist/schist.db")

    assert exc.value.code == 1
    assert "vault.yaml" in capsys.readouterr().err
    assert subprocess.run(["git", "rev-parse", "HEAD"], cwd=vault, capture_output=True,
                          text=True, check=True).stdout == head
    staged = subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=vault,
                            capture_output=True, text=True, check=True).stdout.split()
    assert "vault.yaml" in staged


def test_paths_outside_scope_uses_configured_dirs_for_global(tmp_path):
    """The dynamic scope targets drop a global dir that is empty and untracked,
    which would misreport a staged deletion of its last file as a stray."""
    from schist import git_ops

    vault = tmp_path / "vault"
    vault.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=vault, check=True)
    d = git_ops._global_scope_dirs()[0]
    assert git_ops.paths_outside_scope(str(vault), "global", [f"{d}/last.md"]) == []
    assert git_ops.paths_outside_scope(str(vault), "global", ["vault.yaml"]) == ["vault.yaml"]
    assert git_ops.paths_outside_scope(str(vault), "research", ["research/a.md", "x.md"]) == ["x.md"]


@pytest.mark.parametrize("junk_name", ["plain~", "café~", "my notes.md~", 'a"b~', "a\nb~"])
def test_sync_push_treats_an_ignored_junk_file_as_junk_whatever_its_name(tmp_path, junk_name, capsys):
    """#698: `git status --porcelain` v1 double-quotes a name containing a space,
    newline or `"` even with core.quotePath=off, so `line[3:]` kept the quotes,
    `_is_junk_basename` no longer saw `*~`, and an editor backup was reported as
    a blocking ignored note while the real note stayed staged."""
    import types

    import schist.sync as sync

    vault = _real_spoke_with_origin(tmp_path)
    (Path(vault) / ".gitignore").write_text("*~\n")
    subprocess.run(["git", "add", ".gitignore"], cwd=vault, check=True)
    subprocess.run(["git", "commit", "-qm", "ignore"], cwd=vault, check=True)
    subprocess.run(["git", "push", "-q", "origin", "main"], cwd=vault,
                   check=True, capture_output=True)
    (Path(vault) / "research" / junk_name).write_text("backup\n")
    (Path(vault) / "research" / "real.md").write_text("real\n")

    sync.sync_push(types.SimpleNamespace(force=False), vault, vault + "/.schist/schist.db")

    tree = subprocess.run(["git", "ls-tree", "-r", "--name-only", "-z", "HEAD"],
                          cwd=vault, capture_output=True, check=True).stdout.split(b"\0")
    assert b"research/real.md" in tree
    assert f"research/{junk_name}".encode() not in tree
    assert "excluded by .gitignore" not in capsys.readouterr().err


def test_git_path_output_is_a_filesystem_path_not_replaced_text(tmp_path, monkeypatch):
    """#692: `rev-parse --absolute-git-dir` / `--git-path` output goes into
    Path(). A strict decode raised; `errors="replace"` would silently point at
    a different directory. It must be the exact bytes, as a filesystem path."""
    import schist.sync as sync

    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    git = bindir / "git"
    git.write_text("#!/bin/sh\nprintf '/vault/caf\\351/.git\\n'\nprintf 'warn \\351\\n' >&2\n")
    git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")

    result = sync._run_git_for_path(["git", "rev-parse", "--absolute-git-dir"])

    assert result.returncode == 0
    assert os.fsencode(result.stdout.strip()) == b"/vault/caf\xe9/.git"
    assert os.fsencode(result.stderr) == b"warn \xe9\n"


def test_both_git_path_sites_go_through_the_bytes_helper(tmp_path, monkeypatch):
    """The helper is only worth having if hooks_reinstall (info/exclude) and
    cleanup_stale_git_state (absolute-git-dir) actually use it."""
    import schist.doctor as doctor
    import schist.sync as sync

    seen: list[list[str]] = []

    def helper(argv, timeout=5):
        seen.append(argv)
        out = (str(tmp_path / "git" / "info" / "exclude") if "--git-path" in argv
               else str(tmp_path / "gitdir"))
        return subprocess.CompletedProcess(argv, 0, out + "\n", "")

    monkeypatch.setattr(sync, "_run_git_for_path", helper)

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / ".git").write_text("gitdir: ../gitdir\n")      # a pointer file: takes the rev-parse branch
    (tmp_path / "gitdir").mkdir()
    sync.cleanup_stale_git_state(str(vault), force=False)

    hooks = vault / "hooks"
    monkeypatch.setattr(doctor, "_effective_hooks_dir", lambda p: (hooks, None, None))
    sync.hooks_reinstall(types.SimpleNamespace(force=False), str(vault), "db")

    assert any("--absolute-git-dir" in a for a in seen)
    assert any("--git-path" in a for a in seen)


def test_hooks_reinstall_survives_non_utf8_git_output_end_to_end(tmp_path, monkeypatch):
    """#692 review: hooks_reinstall asks doctor._hooks_dir where hooks live BEFORE
    it reaches the info/exclude lookup, and that call used to decode strictly,
    so the fixed site was unreachable. A fake git that answers every query with
    valid paths but writes undecodable bytes on stderr drives the real flow."""
    import schist.sync as sync

    hooks = tmp_path / "vault" / ".git" / "hooks"
    exclude = tmp_path / "info" / "exclude"
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    git = bindir / "git"
    git.write_text(
        "#!/bin/sh\n"
        "printf 'warning: caf\\351\\n' >&2\n"
        'case "$*" in\n'
        f'  *"--git-path hooks"*) echo "{hooks}";;\n'
        f'  *"--git-path info/exclude"*) echo "{exclude}";;\n'
        "  *) exit 1;;\n"
        "esac\n"
    )
    git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    vault = tmp_path / "vault"
    (vault / ".git").mkdir(parents=True)

    sync.hooks_reinstall(types.SimpleNamespace(force=True), str(vault), "db")

    assert (hooks / "pre-commit").exists() and (hooks / "post-commit").exists()
    assert ".schist/" in exclude.read_text()


class TestPullUnderVaultLock:
    def test_rebase_and_cleanup_run_inside_lock_fetch_outside(self, tmp_path, monkeypatch):
        import fcntl
        import os as _os

        from schist import git_ops, sync

        vault = _make_spoke(tmp_path)

        def lock_is_held():
            fd = _os.open(_os.path.join(vault, ".schist", "write.lock"),
                          _os.O_RDWR | _os.O_CREAT)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
                return False
            except BlockingIOError:
                return True
            finally:
                _os.close(fd)

        seen = {}

        def fake_fetch(v):
            seen["fetch"] = lock_is_held()
            return True, "", "main"

        def fake_cleanup(v, **k):
            seen["cleanup"] = lock_is_held()

        def fake_rebase(v, **k):
            seen["rebase"] = lock_is_held()
            return (True, "")

        monkeypatch.setattr(sync, "_fetch_before_pull", fake_fetch)
        monkeypatch.setattr(sync, "cleanup_stale_git_state", fake_cleanup)
        monkeypatch.setattr(git_ops, "rebase_onto_fetched", fake_rebase)
        monkeypatch.setattr(sync, "_rebuild_index", lambda *a, **k: None)
        sync.sync_pull(MagicMock(autostash=False, force=False), vault,
                       str(Path(vault) / ".schist" / "schist.db"))
        assert seen == {"fetch": False, "cleanup": True, "rebase": True}

    def test_fetch_timeout_is_reported_as_no_response(self, tmp_path, monkeypatch):
        import subprocess as sp

        from schist import git_ops, sync

        monkeypatch.setattr(git_ops, "current_branch", lambda v: "main")

        def boom(*a, **k):
            raise sp.TimeoutExpired(
                "git", 60, output="",
                stderr="ssh: connect to host 192.0.2.1 port 22: Operation timed out\n")

        monkeypatch.setattr(git_ops.subprocess, "run", boom)
        ok, output, _ = sync._fetch_before_pull(_make_spoke(tmp_path))
        assert ok is False
        assert output.startswith(git_ops.PULL_NO_RESPONSE_PREFIX)
        assert "connect to host 192.0.2.1" in output
        assert sync.classify_pull_failure(output) == "timeout"

    def test_unknown_branch_defers_to_the_rebase_step(self, tmp_path, monkeypatch):
        from schist import git_ops, sync

        monkeypatch.setattr(git_ops, "current_branch", lambda v: "")
        assert sync._fetch_before_pull(_make_spoke(tmp_path)) == (True, "", None)

    def test_push_cleanup_locked_except_background_no_commit(self, tmp_path, monkeypatch):
        import fcntl
        import os as _os

        from schist import sync

        vault = _make_spoke(tmp_path)
        held = []

        def probe(v, **k):
            fd = _os.open(_os.path.join(v, ".schist", "write.lock"), _os.O_RDWR | _os.O_CREAT)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held.append(False)
            except BlockingIOError:
                held.append(True)
            finally:
                _os.close(fd)

        monkeypatch.setattr(sync, "cleanup_stale_git_state", probe)

        def run(**kw):
            try:
                sync.sync_push(MagicMock(**kw), vault, "db.sqlite")
            except BaseException:
                pass

        run(no_commit=False, force=False)
        run(no_commit=True, force=False)
        run(no_commit=True, force=True)
        # Rebase state may be a live `sync pull` that holds the lock for its
        # whole rebase: the background push then takes the lock before its
        # cleanup aborts anything (#724).
        for d in ("rebase-merge", "rebase-apply"):
            (Path(vault) / ".git" / d).mkdir()
            run(no_commit=True, force=False)
            (Path(vault) / ".git" / d).rmdir()
        assert held == [True, False, True, True, True]


class TestPullNetworkOutsideLock:
    """#724: `sync pull` fetches outside the vault write lock and rebases onto
    the fetched origin/<branch> inside it, so a slow or unreachable hub never
    holds the lock that every MCP write waits on."""

    @staticmethod
    def _spoke_pair(tmp_path):
        from .test_pull_autostash import _hub_and_two_clones
        other, spoke = _hub_and_two_clones(tmp_path)
        save_spoke_config(str(spoke), SpokeConfig(
            hub=str(tmp_path / "hub.git"), identity="spoke", scope="notes"))
        (spoke / ".git" / "info" / "exclude").write_text(".schist/\n")
        return other, spoke

    @staticmethod
    def _git(cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                              text=True, check=True).stdout

    def _commit(self, repo, name, text, push=False):
        (repo / name).write_text(text)
        self._git(repo, "add", name)
        self._git(repo, "commit", "-qm", f"add {name}")
        if push:
            self._git(repo, "push", "-q", "origin", "main")

    def test_rebase_under_the_lock_does_no_network_fetch(self, tmp_path, monkeypatch):
        from schist import git_ops, sync

        other, spoke = self._spoke_pair(tmp_path)
        self._commit(other, "remote.md", "from the hub\n", push=True)
        self._commit(spoke, "local.md", "local\n")
        real_fetch = sync._fetch_before_pull

        def fetch_then_lose_the_hub(v):
            result = real_fetch(v)
            # Any network access after this point fails.
            (tmp_path / "hub.git").rename(tmp_path / "hub-gone.git")
            return result

        monkeypatch.setattr(sync, "_fetch_before_pull", fetch_then_lose_the_hub)
        monkeypatch.setattr(sync, "_rebuild_index", lambda *a, **k: None)
        sync.sync_pull(MagicMock(autostash=False, force=False), str(spoke), "db")

        assert (spoke / "remote.md").read_text() == "from the hub\n"
        assert (spoke / "local.md").read_text() == "local\n"
        log = self._git(spoke, "log", "--format=%s", "-2").split("\n")
        assert log[:2] == ["add local.md", "add remote.md"]  # rebased, not merged
        assert git_ops.current_branch(str(spoke)) == "main"

    def test_rebase_conflict_is_aborted_and_reported(self, tmp_path, monkeypatch, capsys):
        from schist import sync

        other, spoke = self._spoke_pair(tmp_path)
        self._commit(other, "shared.md", "hub side\n", push=True)
        self._commit(spoke, "shared.md", "spoke side\n")
        monkeypatch.setattr(sync, "_rebuild_index", lambda *a, **k: None)
        with pytest.raises(SystemExit):
            sync.sync_pull(MagicMock(autostash=False, force=False), str(spoke), "db")
        err = capsys.readouterr().err
        assert "pull failed with conflicts" in err
        assert "Local state is unchanged" in err
        assert "shared.md" in err
        assert not (spoke / ".git" / "rebase-merge").exists()
        assert (spoke / "shared.md").read_text() == "spoke side\n"

    def test_unreachable_hub_is_classified_and_never_takes_the_lock(
            self, tmp_path, monkeypatch, capsys):
        from contextlib import contextmanager

        from schist import git_ops, sync

        other, spoke = self._spoke_pair(tmp_path)
        self._git(spoke, "remote", "set-url", "origin", "ssh://git@hub.invalid/vault.git")
        fake_ssh = tmp_path / "fake-ssh"
        fake_ssh.write_text(
            "#!/bin/sh\necho 'ssh: connect to host hub.invalid port 22: "
            "Connection refused' >&2\nexit 255\n")
        fake_ssh.chmod(0o755)
        monkeypatch.setenv("GIT_SSH_COMMAND", str(fake_ssh))
        taken = []

        @contextmanager
        def recording_lock(v, timeout=None):
            taken.append(v)
            yield

        monkeypatch.setattr(git_ops, "vault_write_lock", recording_lock)
        monkeypatch.setattr(sync, "_rebuild_index", lambda *a, **k: None)
        with pytest.raises(SystemExit):
            sync.sync_pull(MagicMock(autostash=False, force=False), str(spoke), "db")
        err = capsys.readouterr().err
        assert "Hub unreachable" in err
        assert "connect to host hub.invalid" in err
        assert taken == []

    def test_a_killed_pull_left_mid_rebase_is_cleared_before_the_fetch(self, tmp_path, monkeypatch):
        from schist import git_ops, sync

        other, spoke = self._spoke_pair(tmp_path)
        self._commit(other, "first.md", "1\n", push=True)
        self._commit(spoke, "local.md", "local\n")
        self._git(spoke, "fetch", "-q", "origin")
        # Stop the rebase partway, as a killed `sync pull` leaves it: rebase
        # state present and HEAD detached, so the branch reads as unknown.
        subprocess.run(["git", "rebase", "-x", "false", "origin/main"], cwd=spoke,
                       capture_output=True)
        assert (spoke / ".git" / "rebase-merge").exists()
        assert git_ops.current_branch(str(spoke)) == ""
        self._commit(other, "second.md", "2\n", push=True)
        monkeypatch.setattr(sync, "_rebuild_index", lambda *a, **k: None)
        sync.sync_pull(MagicMock(autostash=False, force=False), str(spoke), "db")
        assert (spoke / "second.md").exists()
        assert (spoke / "local.md").exists()
        assert git_ops.current_branch(str(spoke)) == "main"


class TestPullLockTimeoutAndBranchGuard:
    """Review fixes for #724: a busy lock skips the pull, a branch switch
    during the unlocked fetch refuses the rebase, and the lock-free
    background push never aborts rebase state."""

    @staticmethod
    def _hold_lock(vault: str):
        import fcntl

        fd = os.open(os.path.join(vault, ".schist", "write.lock"), os.O_RDWR | os.O_CREAT)
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fd

    def test_busy_lock_with_lock_timeout_skips_the_pull(self, tmp_path, monkeypatch, capsys):
        from schist import git_ops, sync

        vault = _make_spoke(tmp_path)
        monkeypatch.setattr(sync, "_fetch_before_pull", lambda v: (True, "", "main"))
        rebased = []
        monkeypatch.setattr(git_ops, "rebase_onto_fetched",
                            lambda *a, **k: (rebased.append(1), (True, ""))[1])
        fd = self._hold_lock(vault)
        try:
            with pytest.raises(SystemExit) as exc:
                sync.sync_pull(types.SimpleNamespace(lock_timeout=0.2, autostash=False),
                               vault, "db")
        finally:
            os.close(fd)
        assert exc.value.code == sync.PULL_LOCK_BUSY_EXIT
        assert rebased == []
        assert "Skipped pull: the vault write lock is busy" in capsys.readouterr().err

    def test_lock_timeout_absent_means_wait(self):
        from schist import sync

        assert sync._lock_timeout(MagicMock()) is None
        assert sync._lock_timeout(types.SimpleNamespace()) is None
        assert sync._lock_timeout(types.SimpleNamespace(lock_timeout=1)) == 1.0

    def test_rebase_refuses_when_the_branch_changed_after_the_fetch(self, tmp_path):
        from schist import git_ops

        repo = tmp_path / "r"
        subprocess.run(["git", "init", "-q", "-b", "drafts", str(repo)], check=True)
        ok, output = git_ops.rebase_onto_fetched(str(repo), fetched_branch="main")
        assert ok is False
        assert "switched from branch 'main' to 'drafts'" in output

    def test_skip_rebase_leaves_rebase_state_alone(self, tmp_path, monkeypatch):
        from schist import sync

        vault = _make_spoke(tmp_path)
        (Path(vault) / ".git" / "rebase-merge").mkdir()
        aborted = []
        monkeypatch.setattr(sync, "_cleanup_rebase_state", lambda v: aborted.append(v))
        sync.cleanup_stale_git_state(vault, force=False, uses_index=False, skip_rebase=True)
        assert aborted == []
        sync.cleanup_stale_git_state(vault, force=False, uses_index=False)
        assert aborted == [vault]


@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "-1"])
def test_lock_seconds_reject_non_finite_and_negative(value):
    import argparse

    from schist import __main__ as cli_main

    with pytest.raises(argparse.ArgumentTypeError):
        cli_main._seconds(value)
    assert cli_main._lock_hold_args(["--vault", "v", "lock", "hold", "--timeout", value]) is None


def test_rebuild_keeps_live_index_readable_during_ingest(tmp_path, monkeypatch):
    """The live index must stay queryable at db_path for the whole ingest.

    Before the staging rebuild, `_rebuild_index` renamed db_path to .db.bak
    and ingested into the live name, so for the length of the ingest every
    reader that did not hold reindex_lock — notably the MCP server, which
    opens the DB read-only on each call — opened either a missing file or a
    schema-only DB and got an empty result set with no error. An empty
    result is indistinguishable from "nothing matches", so a vault-wide
    search silently returned nothing while the rebuild ran.
    """
    import sqlite3

    from schist import sqlite_query as sq
    from schist import sync as sync_mod

    db_path = tmp_path / "schist.db"
    live = sqlite3.connect(db_path)
    live.execute("CREATE TABLE docs (id TEXT PRIMARY KEY)")
    live.execute("INSERT INTO docs VALUES ('live')")
    live.commit()
    live.close()

    seen: dict = {}

    def _peek_then_build(vault_path, dbp):
        # What a concurrent reader sees at the live path mid-ingest.
        seen["live_exists"] = db_path.exists()
        if db_path.exists():
            reader = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                seen["live_rows"] = {r[0] for r in reader.execute("SELECT id FROM docs")}
            except sqlite3.DatabaseError as e:
                seen["live_rows"] = f"ERROR {e}"
            finally:
                reader.close()
        # The rebuild must hand us a path that is not the live one.
        seen["ingest_target_is_live"] = Path(dbp) == db_path
        new = sqlite3.connect(dbp)
        new.execute("CREATE TABLE docs (id TEXT PRIMARY KEY)")
        new.execute("INSERT INTO docs VALUES ('rebuilt')")
        new.commit()
        new.close()

    monkeypatch.setattr(sq, "_run_ingest", _peek_then_build)

    sync_mod._rebuild_index(str(tmp_path / "vault"), str(db_path))

    assert seen["ingest_target_is_live"] is False, "ingest still targets the live DB path"
    assert seen["live_exists"] is True, "live index disappeared during the ingest"
    assert seen["live_rows"] == {"live"}, f"reader saw {seen['live_rows']!r}, not the live index"

    # And the new index is in place once the rebuild returns.
    after = sqlite3.connect(db_path)
    try:
        assert {r[0] for r in after.execute("SELECT id FROM docs")} == {"rebuilt"}
    finally:
        after.close()
    assert not (tmp_path / "schist.db.new").exists(), "staging file left behind"
    assert not (tmp_path / "schist.db.bak").exists(), "backup left behind"


def _git_vault(tmp_path: Path) -> tuple[Path, Path, str]:
    """A git vault with one note and one commit; returns (vault, db, HEAD)."""
    import subprocess

    vault = tmp_path / "vault"
    (vault / "notes").mkdir(parents=True)
    (vault / "notes" / "2026-01-01-seed.md").write_text(
        "---\ntitle: seed\ndate: '2026-01-01'\nstatus: draft\n---\n\nSeed body.\n"
    )
    (vault / ".schist").mkdir()
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "init", "-q"], cwd=vault, check=True)
    subprocess.run(["git", "add", "notes"], cwd=vault, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "seed"], cwd=vault, check=True)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=vault, check=True, capture_output=True, text=True
    ).stdout.strip()
    return vault, vault / ".schist" / "schist.db", head


class TestRebuildIndexStampAndCorruptLive:
    """Real ingest, no monkeypatching of _run_ingest."""

    def test_rebuild_leaves_the_stamp_beside_the_live_index(self, tmp_path):
        from schist.sync import _rebuild_index

        vault, db, head = _git_vault(tmp_path)
        # A stale stamp from an earlier index must be replaced, not kept.
        stamp = db.with_name(db.name + ".ingested-head")
        stamp.write_text("0" * 40 + "\n")

        _rebuild_index(str(vault), str(db))

        assert db.exists()
        assert stamp.read_text().strip() == head
        leftovers = sorted(p.name for p in db.parent.iterdir() if ".new" in p.name)
        assert leftovers == [], f"staging leftovers: {leftovers}"

    def test_rebuild_without_a_head_removes_the_stale_stamp(self, tmp_path):
        import shutil
        from schist.sync import _rebuild_index

        vault, db, _ = _git_vault(tmp_path)
        shutil.rmtree(vault / ".git")  # no HEAD to record any more
        stamp = db.with_name(db.name + ".ingested-head")
        stamp.write_text("0" * 40 + "\n")

        _rebuild_index(str(vault), str(db))

        assert db.exists()
        assert not stamp.exists()
        assert [p.name for p in db.parent.iterdir() if ".new" in p.name] == []

    def test_corrupt_live_index_is_replaced_not_fatal(self, tmp_path, capsys):
        import sqlite3
        from schist.sync import _rebuild_index

        vault, db, head = _git_vault(tmp_path)
        db.write_bytes(b"this is not a sqlite database " * 50)

        _rebuild_index(str(vault), str(db))  # must not raise

        conn = sqlite3.connect(db)
        try:
            assert conn.execute("SELECT count(*) FROM docs").fetchone()[0] == 1
        finally:
            conn.close()
        assert db.with_name(db.name + ".ingested-head").read_text().strip() == head
        assert [p.name for p in db.parent.iterdir() if ".new" in p.name] == []
        assert "corrupt" in capsys.readouterr().err
        # The unreadable file is kept, not destroyed.
        kept = [p for p in db.parent.iterdir() if ".db.bak." in p.name]
        assert len(kept) == 1
        assert kept[0].read_bytes().startswith(b"this is not a sqlite")


class TestRebuildIndexKeepsLiveIndexOnRecoverableErrors:
    """The live index (and its concept aliases, which exist only there) must
    survive every failure that does not prove the live file is corrupt."""

    @staticmethod
    def _seed(tmp_path):
        import sqlite3
        from schist.sync import _rebuild_index

        vault, db, _ = _git_vault(tmp_path)
        (vault / "concepts").mkdir()
        for slug in ("backprop", "backpropagation"):
            (vault / "concepts" / f"{slug}.md").write_text(
                f"---\nconcept: {slug}\ntitle: {slug}\n---\n\nBody.\n"
            )
        _rebuild_index(str(vault), str(db))
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO concept_aliases (duplicate_slug, canonical_slug, reason, created_by) "
            "VALUES ('backprop', 'backpropagation', 'short form', 'tester')"
        )
        conn.commit()
        conn.close()
        return vault, db

    @staticmethod
    def _aliases(db):
        import sqlite3
        conn = sqlite3.connect(db)
        try:
            return conn.execute("SELECT duplicate_slug FROM concept_aliases").fetchall()
        finally:
            conn.close()

    @staticmethod
    def _no_litter(db):
        assert [p.name for p in db.parent.iterdir() if ".new" in p.name or ".bak" in p.name] == []

    @pytest.mark.parametrize("msg", ["disk I/O error", "database or disk is full",
                                     "no such column: reason", "unable to open database file",
                                     "database is locked"])
    def test_operational_errors_keep_the_live_index(self, tmp_path, monkeypatch, msg):
        import sqlite3
        from schist import sync as sync_mod

        vault, db = self._seed(tmp_path)

        def boom(*a, **k):
            raise sqlite3.OperationalError(msg)

        monkeypatch.setattr(sync_mod, "_preserve_side_tables", boom)
        sync_mod._rebuild_index(str(vault), str(db))

        assert self._aliases(db) == [("backprop",)]
        self._no_litter(db)

    def test_ingest_failure_cleans_every_staging_sidecar(self, tmp_path, monkeypatch):
        from schist import sqlite_query as sq
        from schist import sync as sync_mod

        vault, db = self._seed(tmp_path)

        def fail_after_litter(vault_path, dbp):
            for suffix in ("", "-wal", "-shm", ".ingested-head", ".lock"):
                Path(dbp + suffix).write_text("x")
            raise RuntimeError("ingest blew up")

        monkeypatch.setattr(sq, "_run_ingest", fail_after_litter)
        sync_mod._rebuild_index(str(vault), str(db))

        assert self._aliases(db) == [("backprop",)]
        self._no_litter(db)

    def test_backup_move_failure_keeps_the_live_index(self, tmp_path, monkeypatch):
        from schist import sync as sync_mod

        vault, db = self._seed(tmp_path)

        def boom(src, dst):
            raise OSError("nfs hiccup")

        monkeypatch.setattr(sync_mod, "_move_db_with_wal", boom)
        sync_mod._rebuild_index(str(vault), str(db))

        assert self._aliases(db) == [("backprop",)]
        self._no_litter(db)

    def test_swap_failure_restores_the_previous_index(self, tmp_path, monkeypatch):
        from schist import sync as sync_mod

        vault, db = self._seed(tmp_path)
        real = sync_mod._move_db_with_wal

        def fail_staging_move(src, dst):
            if src.name.endswith(".db.new"):
                raise OSError("nfs hiccup")
            real(src, dst)

        monkeypatch.setattr(sync_mod, "_move_db_with_wal", fail_staging_move)
        sync_mod._rebuild_index(str(vault), str(db))

        assert self._aliases(db) == [("backprop",)]
        self._no_litter(db)

    @pytest.mark.parametrize("dirname", ["odd%20name", "odd?name#frag"])
    def test_corrupt_index_is_replaced_under_a_path_with_uri_characters(
        self, tmp_path, dirname
    ):
        """A path with `%`, `?` or `#` must not turn the corruption probe into
        an OperationalError (which reads as "not corrupt" and skips forever)."""
        import shutil
        import sqlite3
        from schist.sync import _rebuild_index

        vault, db, _ = _git_vault(tmp_path)
        odd = tmp_path / dirname
        odd.mkdir()
        odd_db = odd / "schist.db"
        odd_db.write_bytes(b"this is not a sqlite database " * 50)
        shutil.rmtree(vault / ".schist")

        _rebuild_index(str(vault), str(odd_db))

        conn = sqlite3.connect(odd_db)
        try:
            assert conn.execute("SELECT count(*) FROM docs").fetchone()[0] == 1
        finally:
            conn.close()
