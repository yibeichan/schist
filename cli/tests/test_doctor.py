# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for schist doctor command."""

import json
import os
import sqlite3
import subprocess
import threading
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from schist.doctor import (
    CheckResult,
    _mcp_dist_dir_from_config,
    check_git,
    check_hooks_freshness,
    check_hooks_path,
    check_hooks_path,
    check_ingest_available,
    check_mcp_config,
    check_mcp_schema_alignment,
    check_mcp_vocab_alignment,
    check_node,
    check_post_commit_hook,
    check_pre_commit_hook,
    _effective_hooks_dir,
    check_hub_pre_receive_hook,
    check_python,
    check_root_gitignore,
    check_stale_atomic_temps,
    check_schist_yaml,
    check_spoke_identity_env,
    check_skill_tool_references,
    check_spoke,
    check_sqlite,
    check_uv,
    check_vault_access,
    check_vault_exists,
    check_vault_is_git,
    check_vault_location,
    run_doctor,
)
from schist.sync import HOOK_VERSION, POST_COMMIT_HOOK, PRE_COMMIT_HOOK


# ---------------------------------------------------------------------------
# Individual check tests
# ---------------------------------------------------------------------------


class TestCheckPython:
    def test_pass(self):
        r = check_python()
        assert r.status == "PASS"
        assert r.label == "Python"

    def test_fail(self):
        with patch("schist.doctor.sys") as mock_sys:
            mock_sys.version_info = (3, 11, 0)
            r = check_python()
            assert r.status == "FAIL"
            assert r.fix is not None


class TestCheckNode:
    def test_pass(self):
        r = check_node()
        # May pass or fail depending on test environment
        assert r.status in ("PASS", "FAIL")
        assert r.label == "Node.js"

    def test_not_found(self):
        with patch("shutil.which", return_value=None):
            r = check_node()
            assert r.status == "FAIL"

    def test_old_version(self):
        with patch("shutil.which", return_value="/usr/bin/node"):
            with patch("subprocess.run") as mock_run:
                mock_run.return_value = subprocess.CompletedProcess(
                    args=[], returncode=0, stdout="v18.0.0\n"
                )
                r = check_node()
                assert r.status == "FAIL"

    @pytest.mark.parametrize("version,status", [
        ("v20.19.0", "FAIL"),  # PASSed while MIN_NODE said 20 (#631)
        ("v21.7.3", "FAIL"),
        ("v22.0.0", "PASS"),
        ("v24.1.0", "PASS"),
    ])
    def test_floor_matches_the_mcp_server_engines(self, version, status):
        """mcp-server requires node >=22 (better-sqlite3 v13); doctor must not
        green-light a Node the server cannot run on."""
        with patch("shutil.which", return_value="/usr/bin/node"):
            with patch("subprocess.run") as mock_run:
                mock_run.return_value = subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=f"{version}\n"
                )
                r = check_node()
        assert r.status == status
        if status == "FAIL":
            assert "22+" in (r.fix or "")

    def test_not_found_remedy_names_the_same_floor(self):
        with patch("shutil.which", return_value=None):
            r = check_node()
        assert "22+" in (r.fix or "")


class TestCheckUv:
    def test_pass_when_installed(self):
        with patch("shutil.which", return_value="/usr/local/bin/uv"):
            with patch("subprocess.run") as mock_run:
                mock_run.return_value = subprocess.CompletedProcess(
                    args=[], returncode=0, stdout="uv 0.5.24\n"
                )
                r = check_uv()
                assert r.status == "PASS"
                assert r.label == "uv"
                assert "0.5.24" in r.message

    def test_warn_when_missing(self):
        with patch("shutil.which", return_value=None):
            r = check_uv()
            assert r.status == "WARN"
            assert r.label == "uv"
            assert "not found" in r.message
            # Recommendation should mention uv install + pip fallback so users
            # know they can keep going either way.
            assert r.fix and "astral.sh" in r.fix and "pip" in r.fix

    def test_warn_when_subprocess_raises(self):
        # uv binary present but `uv --version` throws (timeout, broken install,
        # permission error, etc.) — surface a WARN with an install pointer
        # rather than crashing the whole doctor run.
        with patch("shutil.which", return_value="/usr/local/bin/uv"):
            with patch("subprocess.run", side_effect=OSError("permission denied")):
                r = check_uv()
                assert r.status == "WARN"
                assert r.label == "uv"
                assert "error" in r.message
                assert r.fix and "astral.sh" in r.fix


class TestCheckGit:
    def test_pass(self):
        r = check_git()
        assert r.status in ("PASS", "FAIL")

    def test_not_found(self):
        with patch("shutil.which", return_value=None):
            r = check_git()
            assert r.status == "FAIL"

    def test_old_version(self):
        with patch("shutil.which", return_value="/usr/bin/git"):
            with patch("subprocess.run") as mock_run:
                mock_run.return_value = subprocess.CompletedProcess(
                    args=[], returncode=0, stdout="git version 2.17.1\n"
                )
                r = check_git()
                assert r.status == "FAIL"


class TestCheckVaultExists:
    def test_no_path(self):
        r = check_vault_exists(None)
        assert r.status == "SKIP"

    def test_exists(self, tmp_path):
        r = check_vault_exists(str(tmp_path))
        assert r.status == "PASS"

    def test_not_exists(self):
        r = check_vault_exists("/nonexistent/path/vault")
        assert r.status == "FAIL"


class TestCheckVaultIsGit:
    def test_no_path(self):
        r = check_vault_is_git(None)
        assert r.status == "SKIP"

    def test_is_git(self, tmp_path):
        (tmp_path / ".git").mkdir()
        r = check_vault_is_git(str(tmp_path))
        assert r.status == "PASS"

    def test_not_git(self, tmp_path):
        r = check_vault_is_git(str(tmp_path))
        assert r.status == "FAIL"


class TestCheckVaultLocation:
    """A vault inside a cloud-sync folder FAILs: sync clients rewrite files
    under .git and leave conflict copies, which corrupts the repository."""

    @pytest.fixture
    def home(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr("pathlib.Path.home", lambda: home)
        return home

    def test_no_path(self):
        assert check_vault_location(None).status == "SKIP"

    def test_missing_vault_skips(self, home):
        assert check_vault_location(str(home / "nope")).status == "SKIP"

    def test_plain_home_folder_passes(self, home):
        vault = home / "schist-vault"
        vault.mkdir()
        assert check_vault_location(str(vault)).status == "PASS"

    @pytest.mark.parametrize("root", [
        "Dropbox",
        "Dropbox (Personal)",
        "OneDrive",
        "OneDrive - MIT",
        "Google Drive",
        "My Drive",
        "Box",
        "pCloud Drive",
        "pCloudDrive",
        "Box Sync",
        "iCloudDrive",
        "Sync",
        "Nextcloud",
        "ownCloud",
        "Seafile",
        "MEGA",
        "MEGAsync",
        "Insync",
        "SynologyDrive",
        "Tresorit",
        "Library/Mobile Documents/com~apple~CloudDocs",
        "Library/CloudStorage/GoogleDrive-me@example.org/My Drive",
    ])
    def test_vault_in_sync_folder_fails(self, home, root):
        vault = home / root / "notes" / "vault"
        vault.mkdir(parents=True)
        r = check_vault_location(str(vault))
        assert r.status == "FAIL", r
        assert ".git" in r.message
        assert r.fix

    def test_vault_that_is_the_sync_folder_itself_fails(self, home):
        (home / "Dropbox").mkdir()
        assert check_vault_location(str(home / "Dropbox")).status == "FAIL"

    def test_sync_folder_name_deeper_down_passes(self, home):
        # Only folders at the sync client's own location count; a project
        # folder that happens to be called "Box" does not.
        vault = home / "code" / "Box" / "vault"
        vault.mkdir(parents=True)
        assert check_vault_location(str(vault)).status == "PASS"

    def test_two_level_root_needs_its_parent(self, home):
        # "CloudStorage" counts only as Library/CloudStorage.
        vault = home / "Projects" / "CloudStorage" / "vault"
        vault.mkdir(parents=True)
        assert check_vault_location(str(vault)).status == "PASS"

    def test_home_reached_through_a_symlink(self, tmp_path, monkeypatch):
        # ORCD-style: $HOME is a symlink, the vault path is given resolved.
        real = tmp_path / "real-home"
        (real / "Dropbox" / "vault").mkdir(parents=True)
        link = tmp_path / "home"
        link.symlink_to(real)
        monkeypatch.setattr("pathlib.Path.home", lambda: link)
        r = check_vault_location(str(real / "Dropbox" / "vault"))
        assert r.status == "FAIL"

    def test_symlink_into_sync_folder_fails(self, home):
        target = home / "Dropbox" / "vault"
        target.mkdir(parents=True)
        link = home / "schist-vault"
        link.symlink_to(target)
        assert check_vault_location(str(link)).status == "FAIL"

    @pytest.mark.parametrize("folder", ["Documents", "Desktop"])
    def test_macos_documents_or_desktop_warns(self, home, monkeypatch, folder):
        # iCloud syncs these only with "Desktop & Documents Folders" on,
        # which doctor cannot read, so it warns instead of failing.
        import schist.doctor as d
        monkeypatch.setattr(d.sys, "platform", "darwin")
        vault = home / folder / "schist-vault"
        vault.mkdir(parents=True)
        r = check_vault_location(str(vault))
        assert r.status == "WARN", r
        assert "iCloud" in r.message
        assert r.fix

    def test_documents_outside_macos_passes(self, home, monkeypatch):
        import schist.doctor as d
        monkeypatch.setattr(d.sys, "platform", "linux")
        vault = home / "Documents" / "schist-vault"
        vault.mkdir(parents=True)
        assert check_vault_location(str(vault)).status == "PASS"

    def test_macos_sync_folder_still_fails(self, home, monkeypatch):
        import schist.doctor as d
        monkeypatch.setattr(d.sys, "platform", "darwin")
        vault = home / "Dropbox" / "vault"
        vault.mkdir(parents=True)
        assert check_vault_location(str(vault)).status == "FAIL"

    def test_macos_symlink_into_documents_warns(self, home, monkeypatch):
        import schist.doctor as d
        monkeypatch.setattr(d.sys, "platform", "darwin")
        target = home / "Documents" / "vault"
        target.mkdir(parents=True)
        link = home / "schist-vault"
        link.symlink_to(target)
        assert check_vault_location(str(link)).status == "WARN"

    def test_macos_vault_at_documents_itself_warns(self, home, monkeypatch):
        import schist.doctor as d
        monkeypatch.setattr(d.sys, "platform", "darwin")
        (home / "Documents").mkdir()
        assert check_vault_location(str(home / "Documents")).status == "WARN"

    def test_macos_documents_via_symlinked_home_warns(
            self, tmp_path, monkeypatch):
        import schist.doctor as d
        monkeypatch.setattr(d.sys, "platform", "darwin")
        real = tmp_path / "real-home"
        (real / "Documents" / "vault").mkdir(parents=True)
        link = tmp_path / "home"
        link.symlink_to(real)
        monkeypatch.setattr("pathlib.Path.home", lambda: link)
        r = check_vault_location(str(real / "Documents" / "vault"))
        assert r.status == "WARN"

    def test_macos_documents_link_into_sync_folder_fails(
            self, home, monkeypatch):
        # The FAIL for the sync folder wins over the WARN for Documents.
        import schist.doctor as d
        monkeypatch.setattr(d.sys, "platform", "darwin")
        target = home / "Dropbox" / "real"
        target.mkdir(parents=True)
        (home / "Documents").mkdir()
        link = home / "Documents" / "vault"
        link.symlink_to(target)
        assert check_vault_location(str(link)).status == "FAIL"

    @pytest.mark.parametrize("folder,expect", [
        ("dropbox", "FAIL"), ("documents", "WARN"), ("DESKTOP", "WARN"),
    ])
    def test_macos_names_compare_case_insensitively(
            self, home, monkeypatch, folder, expect):
        import schist.doctor as d
        monkeypatch.setattr(d.sys, "platform", "darwin")
        vault = home / folder / "vault"
        vault.mkdir(parents=True)
        assert check_vault_location(str(vault)).status == expect

    def test_linux_names_compare_case_sensitively(self, home, monkeypatch):
        import schist.doctor as d
        monkeypatch.setattr(d.sys, "platform", "linux")
        vault = home / "dropbox" / "vault"
        vault.mkdir(parents=True)
        assert check_vault_location(str(vault)).status == "PASS"

    def test_git_dir_symlinked_into_sync_folder_fails(self, home):
        gitdir = home / "Dropbox" / "vault.git"
        gitdir.mkdir(parents=True)
        vault = home / "schist-vault"
        vault.mkdir()
        (vault / ".git").symlink_to(gitdir)
        r = check_vault_location(str(vault))
        assert r.status == "FAIL"
        assert "git directory" in r.message

    def test_gitdir_file_into_sync_folder_fails(self, home):
        gitdir = home / "Dropbox" / "vault.git"
        gitdir.mkdir(parents=True)
        vault = home / "schist-vault"
        vault.mkdir()
        (vault / ".git").write_text(f"gitdir: {gitdir}\n")
        assert check_vault_location(str(vault)).status == "FAIL"

    def test_relative_gitdir_file_is_resolved_from_the_vault(self, home):
        (home / "Dropbox" / "vault.git").mkdir(parents=True)
        vault = home / "schist-vault"
        vault.mkdir()
        (vault / ".git").write_text("gitdir: ../Dropbox/vault.git\n")
        assert check_vault_location(str(vault)).status == "FAIL"

    def test_sync_folder_that_is_a_symlink_matches_its_target(
            self, home, tmp_path):
        # ~/Dropbox moved to another disk and linked back; the vault is
        # given by its real path.
        moved = tmp_path / "disk" / "Dropbox"
        (moved / "vault").mkdir(parents=True)
        (home / "Dropbox").symlink_to(moved)
        r = check_vault_location(str(moved / "vault"))
        assert r.status == "FAIL"
        assert str(home / "Dropbox") in r.message

    def test_dotdot_in_vault_path_is_resolved(self, home):
        (home / "Dropbox").mkdir()
        (home / "schist-vault").mkdir()
        r = check_vault_location(str(home / "Dropbox" / ".." / "schist-vault"))
        assert r.status == "PASS", r

    def test_fail_fix_says_to_move_the_vault(self, home):
        vault = home / "Dropbox" / "vault"
        vault.mkdir(parents=True)
        fix = check_vault_location(str(vault)).fix
        assert fix.startswith("Move the vault to a folder that is not synced")

    def test_git_dir_fix_covers_a_vault_that_is_not_a_spoke(self, home):
        gitdir = home / "Dropbox" / "vault.git"
        gitdir.mkdir(parents=True)
        vault = home / "schist-vault"
        vault.mkdir()
        (vault / ".git").symlink_to(gitdir)
        assert "Otherwise, move the git directory" in check_vault_location(
            str(vault)).fix

    def test_gitdir_file_is_read_only_at_its_start(self, home, monkeypatch):
        import builtins
        gitdir = home / "Dropbox" / "vault.git"
        gitdir.mkdir(parents=True)
        vault = home / "schist-vault"
        vault.mkdir()
        (vault / ".git").write_text(f"gitdir: {gitdir}\n" + "x" * 100000)
        sizes = []
        real_open = builtins.open

        def spy(file, mode="r", *a, **k):
            f = real_open(file, mode, *a, **k)
            if str(file).endswith(".git") and "b" in mode:
                real_read = f.read

                class F:
                    def __enter__(self):
                        return self

                    def __exit__(self, *e):
                        f.close()

                    def read(self, n=-1):
                        sizes.append(n)
                        return real_read(n)
                return F()
            return f

        monkeypatch.setattr(builtins, "open", spy)
        assert check_vault_location(str(vault)).status == "FAIL"
        assert sizes and all(0 < n <= 4096 for n in sizes)

    def test_fail_fix_says_to_push_first(self, home):
        vault = home / "Dropbox" / "vault"
        vault.mkdir(parents=True)
        assert "schist sync push" in check_vault_location(str(vault)).fix

    def test_pass_message_is_limited_to_known_folders(self, home):
        vault = home / "schist-vault"
        vault.mkdir()
        assert "known" in check_vault_location(str(vault)).message

    def test_macos_compare_ignores_the_case_of_the_typed_path(self):
        # Resolving keeps the case the user typed, so on macOS the vault's
        # own spelling must be compared case-insensitively too.
        from schist.doctor import _within
        assert _within(Path("/h/dropbox/v"), Path("/h/Dropbox"), True)
        assert _within(Path("/h/Dropbox"), Path("/h/DROPBOX"), True)
        assert not _within(Path("/h/dropbox/v"), Path("/h/Dropbox"), False)
        assert not _within(Path("/h/dropboxes/v"), Path("/h/Dropbox"), True)

    def test_macos_sync_folder_inside_documents_fails(self, home, monkeypatch):
        # ~/Dropbox is a link into ~/Documents: the vault is in both, and
        # the FAIL for the sync folder wins over the WARN for Documents.
        import schist.doctor as d
        monkeypatch.setattr(d.sys, "platform", "darwin")
        real = home / "Documents" / "Dropbox"
        (real / "vault").mkdir(parents=True)
        (home / "Dropbox").symlink_to(real)
        r = check_vault_location(str(real / "vault"))
        assert r.status == "FAIL", r
        assert "a link to" in r.message

    def test_unlistable_home_falls_back_to_the_path_spelling(
            self, home, monkeypatch):
        vault = home / "Dropbox" / "vault"
        vault.mkdir(parents=True)
        (home / "schist-vault").mkdir()
        real_iterdir = Path.iterdir

        def iterdir(self):
            if self == home:
                raise PermissionError("no listing")
            return real_iterdir(self)

        monkeypatch.setattr(Path, "iterdir", iterdir)
        assert check_vault_location(str(vault)).status == "FAIL"
        assert check_vault_location(str(home / "schist-vault")).status == "PASS"

    def test_folder_holding_folds_the_typed_case(self, home):
        # On a case-insensitive disk the vault's path keeps the case the
        # user typed; _folder_holding must match it against ~/Dropbox.
        from schist.doctor import _SYNC_ROOTS, _folder_holding
        (home / "Dropbox").mkdir()
        typed = home / "dropbox" / "vault"
        assert _folder_holding([typed], _SYNC_ROOTS, True) is not None
        assert _folder_holding([typed], _SYNC_ROOTS, False) is None

    def _unlistable_home(self, home, monkeypatch):
        real_iterdir = Path.iterdir

        def iterdir(self):
            if self in (home, home.resolve()):
                raise PermissionError("no listing")
            return real_iterdir(self)

        monkeypatch.setattr(Path, "iterdir", iterdir)

    def test_unlistable_home_fallback_folds_case(self, home, monkeypatch):
        from schist.doctor import _SYNC_ROOTS, _folder_holding
        self._unlistable_home(home, monkeypatch)
        typed = home / "dropbox" / "vault"
        assert _folder_holding([typed], _SYNC_ROOTS, True) is not None
        assert _folder_holding([typed], _SYNC_ROOTS, False) is None

    def test_unlistable_home_fallback_folds_the_home_part_too(
            self, home, monkeypatch):
        from schist.doctor import _SYNC_ROOTS, _folder_holding
        self._unlistable_home(home, monkeypatch)
        typed = Path(str(home).upper()) / "Dropbox" / "vault"
        assert _folder_holding([typed], _SYNC_ROOTS, True) is not None
        assert _folder_holding([typed], _SYNC_ROOTS, False) is None

    def test_unlistable_symlinked_home_fallback_uses_the_real_home(
            self, tmp_path, monkeypatch):
        from schist.doctor import _SYNC_ROOTS, _folder_holding
        real = tmp_path / "real-home"
        (real / "Dropbox" / "vault").mkdir(parents=True)
        link = tmp_path / "home"
        link.symlink_to(real)
        monkeypatch.setattr("pathlib.Path.home", lambda: link)
        self._unlistable_home(link, monkeypatch)
        hit = _folder_holding([real / "Dropbox" / "vault"], _SYNC_ROOTS, False)
        assert hit is not None

    def test_symlinked_home_is_not_called_a_link(self, tmp_path, monkeypatch):
        real = tmp_path / "real-home"
        (real / "Dropbox" / "vault").mkdir(parents=True)
        link = tmp_path / "home"
        link.symlink_to(real)
        monkeypatch.setattr("pathlib.Path.home", lambda: link)
        r = check_vault_location(str(link / "Dropbox" / "vault"))
        assert r.status == "FAIL"
        assert "a link to" not in r.message

    def test_git_dir_fail_says_to_move_the_git_directory(self, home):
        gitdir = home / "Dropbox" / "vault.git"
        gitdir.mkdir(parents=True)
        vault = home / "schist-vault"
        vault.mkdir()
        (vault / ".git").symlink_to(gitdir)
        r = check_vault_location(str(vault))
        assert r.fix.startswith("Move the git directory")

    def test_home_is_listed_once(self, home, monkeypatch):
        (home / "schist-vault").mkdir()
        calls = []
        real_iterdir = Path.iterdir

        def iterdir(self):
            calls.append(self)
            return real_iterdir(self)

        monkeypatch.setattr(Path, "iterdir", iterdir)
        check_vault_location(str(home / "schist-vault"))
        assert calls.count(home) == 1

    def test_tilde_path_is_expanded(self, home, monkeypatch):
        (home / "Dropbox" / "vault").mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        assert check_vault_location("~/Dropbox/vault").status == "FAIL"

    def test_run_doctor_includes_the_check(self, home, capsys):
        vault = home / "Dropbox" / "vault"
        vault.mkdir(parents=True)
        labels = {r.label: r.status for r in run_doctor(str(vault), None)}
        assert labels.get("Vault location") == "FAIL"


class TestCheckSchistYaml:
    def test_no_path(self):
        r = check_schist_yaml(None)
        assert r.status == "SKIP"

    def test_valid(self, tmp_path):
        (tmp_path / "schist.yaml").write_text(yaml.dump({"name": "test"}))
        r = check_schist_yaml(str(tmp_path))
        assert r.status == "PASS"

    def test_utf8_participant_names_pass_under_an_ascii_locale(
        self, tmp_path, run_in_ascii_locale
    ):
        """#866: a locale-codec read reported valid YAML as an invalid file."""
        (tmp_path / "schist.yaml").write_bytes(
            "participants:\n  - Björn\n".encode("utf-8")
        )
        out = run_in_ascii_locale(
            "import sys; from schist.doctor import check_schist_yaml; "
            "r = check_schist_yaml(sys.argv[1]); print(r.status, r.message)",
            str(tmp_path),
        )
        assert out.returncode == 0, out.stderr
        assert out.stdout.strip() == "PASS valid"

    def test_missing(self, tmp_path):
        r = check_schist_yaml(str(tmp_path))
        assert r.status == "FAIL"

    def test_invalid(self, tmp_path):
        (tmp_path / "schist.yaml").write_text("{{invalid")
        r = check_schist_yaml(str(tmp_path))
        assert r.status == "FAIL"


class TestCheckSqlite:
    def test_no_path(self):
        r = check_sqlite(None, None)
        assert r.status == "SKIP"

    def test_valid(self, tmp_path):
        db = tmp_path / ".schist" / "schist.db"
        db.parent.mkdir(parents=True)
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE docs (id TEXT)")
        conn.execute("INSERT INTO docs VALUES ('x')")
        conn.execute("CREATE TABLE concepts (id TEXT)")
        conn.execute("CREATE TABLE edges (source TEXT, target TEXT)")
        conn.commit()
        conn.close()
        r = check_sqlite(str(tmp_path), str(db))
        assert r.status == "PASS"
        assert "1 docs" in r.message

    def test_missing_db(self, tmp_path):
        r = check_sqlite(str(tmp_path), None)
        assert r.status == "FAIL"


def _real_repo(path: Path) -> Path:
    """A REAL git repo. The hook checks ask git where it looks for hooks, and
    git refuses a directory that only *looks* like a repo — several fixtures
    here used to `mkdir .git/hooks` and were silently tolerated by the old
    hand-rolled path resolution."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path


def _real_bare_hub(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "--bare", str(path)], check=True)
    return path


@pytest.mark.parametrize("check", [check_pre_commit_hook, check_post_commit_hook])
def test_missing_hook_fails_doctor_exit(tmp_path, monkeypatch, check):
    from types import SimpleNamespace
    from schist import doctor

    vault = str(_real_repo(tmp_path))
    monkeypatch.setattr(doctor, "run_doctor", lambda *args, **kwargs: [check(vault)])
    with pytest.raises(SystemExit) as exc:
        doctor.doctor(SimpleNamespace(vault=vault))
    assert exc.value.code == 1


class TestCheckPostCommitHook:
    def test_no_path(self):
        r = check_post_commit_hook(None)
        assert r.status == "SKIP"

    def test_installed(self, tmp_path):
        hooks = _real_repo(tmp_path) / ".git" / "hooks"
        hooks.mkdir(parents=True, exist_ok=True)
        hook = hooks / "post-commit"
        hook.write_text("#!/bin/sh\n")
        # chmod added with #460: git only runs an executable hook, so a
        # non-executable one is not an "installed" hook in any useful sense.
        hook.chmod(0o755)
        r = check_post_commit_hook(str(tmp_path))
        assert r.status == "PASS"

    def test_installed_but_not_executable(self, tmp_path):
        """#460: git SKIPS a non-executable hook silently, so auto-ingest is
        dead while doctor reports PASS and the index drifts from the notes."""
        import os
        hooks = _real_repo(tmp_path) / ".git" / "hooks"
        hooks.mkdir(parents=True, exist_ok=True)
        hook = hooks / "post-commit"
        hook.write_text("#!/bin/sh\n")
        hook.chmod(0o644)
        if os.access(hook, os.X_OK):  # pragma: no cover - root ignores mode bits
            import pytest as _pytest
            _pytest.skip("running as root: mode bits don't gate os.access")
        r = check_post_commit_hook(str(tmp_path))
        assert r.status == "FAIL"
        assert "not executable" in r.message
        assert "chmod +x" in (r.fix or "")

    def test_missing(self, tmp_path):
        _real_repo(tmp_path)
        r = check_post_commit_hook(str(tmp_path))
        assert r.status == "FAIL"


class TestCheckPreCommitHook:
    """#536 — the pre-commit hook is the staged-secret scanner, and doctor had
    no check for it at all. `check_hooks_freshness` reads its version marker,
    which needs only READ permission, so a hook git would never run reported
    PASS."""

    def test_no_path(self):
        r = check_pre_commit_hook(None)
        assert r.status == "SKIP"

    def test_installed(self, tmp_path):
        hooks = _real_repo(tmp_path) / ".git" / "hooks"
        hooks.mkdir(parents=True, exist_ok=True)
        hook = hooks / "pre-commit"
        hook.write_text("#!/bin/sh\n")
        hook.chmod(0o755)
        assert check_pre_commit_hook(str(tmp_path)).status == "PASS"

    def test_installed_but_not_executable(self, tmp_path):
        """The severe half of #460: git skips it silently, so `git commit`
        stops scanning for secrets and says nothing."""
        import os
        hooks = _real_repo(tmp_path) / ".git" / "hooks"
        hooks.mkdir(parents=True, exist_ok=True)
        hook = hooks / "pre-commit"
        hook.write_text("#!/bin/sh\n")
        hook.chmod(0o644)
        if os.access(hook, os.X_OK):  # pragma: no cover - root ignores mode bits
            import pytest as _pytest
            _pytest.skip("running as root: mode bits don't gate os.access")
        r = check_pre_commit_hook(str(tmp_path))
        assert r.status == "FAIL"
        assert "not executable" in r.message
        assert "NOT being scanned" in r.message
        assert "chmod +x" in (r.fix or "")

    def test_missing(self, tmp_path):
        _real_repo(tmp_path)
        r = check_pre_commit_hook(str(tmp_path))
        assert r.status == "FAIL"
        # Not vacuous: it must fail for ABSENCE, not because the fixture is
        # not a repo (which is its own, differently-worded failure).
        assert "not installed" in r.message


class TestHookChecksRespectHooksPath:
    """#532 — every hook check inspected .git/hooks unconditionally. With
    core.hooksPath set, git runs hooks from somewhere else, so those checks
    reported on files git will never execute: a PASS that is a false assurance
    about the secret scanner, sitting next to a WARN that reads as 'unusual but
    fine'."""

    def _repo(self, tmp_path, hooks_path_value):
        import subprocess
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
        subprocess.run(["git", "-C", str(tmp_path), "config",
                        "core.hooksPath", hooks_path_value], check=True)
        return tmp_path

    def test_relative_hooks_path_is_where_the_hook_is_found(self, tmp_path):
        repo = self._repo(tmp_path, "team-hooks")
        # The DEFAULT location has a good hook; git will not run it.
        default = repo / ".git" / "hooks"
        default.mkdir(parents=True, exist_ok=True)
        (default / "pre-commit").write_text("#!/bin/sh\n")
        (default / "pre-commit").chmod(0o755)
        r = check_pre_commit_hook(str(repo))
        assert r.status == "FAIL", "must not pass on a hook git never runs"
        assert "team-hooks" in r.message
        # Reinstall now writes to Git's effective hooks directory.
        assert "team-hooks" in (r.fix or "")
        assert "hooks reinstall" in (r.fix or "")

        # Put it where git actually looks.
        real = repo / "team-hooks"
        real.mkdir()
        (real / "pre-commit").write_text("#!/bin/sh\n")
        (real / "pre-commit").chmod(0o755)
        r = check_pre_commit_hook(str(repo))
        assert r.status == "PASS"
        assert "core.hooksPath" in r.message

    def test_empty_hooks_path_is_not_the_same_as_unset(self, tmp_path):
        """Verified against real git: `core.hooksPath = ""` runs NO hook from
        .git/hooks. Treating set-but-empty as unset made doctor report
        `PASS | installed` on the default pre-commit while git ran nothing —
        a false all-clear on a disabled secret scanner, which is the exact
        defect class this check exists to catch."""
        repo = self._repo(tmp_path, "")
        default = repo / ".git" / "hooks"
        default.mkdir(parents=True, exist_ok=True)
        for name in ("pre-commit", "post-commit"):
            (default / name).write_text("#!/bin/sh\n")
            (default / name).chmod(0o755)

        for check in (check_pre_commit_hook, check_post_commit_hook):
            r = check(str(repo))
            assert r.status == "FAIL", f"{check.__name__} must not pass on a disabled hook"
            assert "empty value" in r.message
            assert "--unset core.hooksPath" in (r.fix or "")
        assert check_hooks_freshness(str(repo)).status == "FAIL"

    def test_hooks_path_check_agrees_with_the_hook_checks(self, tmp_path):
        """One doctor run must not contradict itself. check_hooks_path did its
        own `--get` + truthiness test, so with an empty core.hooksPath three
        checks FAILed "no hooks run" while it reported "PASS | uses default
        .git/hooks/" — the same empty-vs-unset defect, surviving in the
        sibling check three functions away from the ones that fixed it."""
        repo = self._repo(tmp_path, "")
        assert check_hooks_path(str(repo)).status == "FAIL"
        assert check_pre_commit_hook(str(repo)).status == "FAIL"

    def test_empty_hookspath_message_names_no_directory(self, tmp_path):
        """#550: the message hardcoded ".git/hooks", but this string is shared
        with the bare-repo hub check, whose hooks live at <repo>/hooks — so it
        stated a path that does not exist there. It must describe the
        condition, not guess a location."""
        import subprocess as sp
        hub = _real_bare_hub(tmp_path / "hub.git")
        sp.run(["git", "--git-dir", str(hub), "config", "core.hooksPath", ""], check=True)
        r = check_hub_pre_receive_hook(str(hub))
        assert r.status == "FAIL"
        assert ".git/hooks" not in r.message
        assert "no hooks directory" in r.message
        assert "pre-receive" in r.message

    def test_stale_fix_names_the_hook_that_is_actually_stale(self, tmp_path):
        """#548: the stale remedy was built for "pre-commit" unconditionally,
        so a vault whose POST-commit was stale got instructions pointing at
        the other hook — and under a redirect those instructions carry a
        symlink path, making the wrong name actively misleading."""
        from schist import sync as sync_mod
        repo = _real_repo(tmp_path)
        hooks = repo / ".git" / "hooks"
        hooks.mkdir(parents=True, exist_ok=True)
        # pre-commit current, post-commit stale.
        (hooks / "pre-commit").write_text(
            f"#!/bin/sh\n# schist-hook-version: {sync_mod.HOOK_VERSION}\n")
        (hooks / "post-commit").write_text("#!/bin/sh\n# schist-hook-version: 1\n")
        r = check_hooks_freshness(str(repo))
        assert r.status == "WARN"
        assert "post-commit" in r.message
        assert "post-commit" in (r.fix or ""), r.fix
        assert "pre-commit" not in (r.fix or ""), r.fix

    def test_a_directory_named_like_a_hook_is_not_a_hook(self, tmp_path):
        """os.access(X_OK) is true for a directory, so without an is_file()
        guard a directory named `pre-commit` reported PASS | installed."""
        repo = _real_repo(tmp_path)
        d = repo / ".git" / "hooks"
        d.mkdir(parents=True, exist_ok=True)
        (d / "pre-commit").mkdir()
        r = check_pre_commit_hook(str(repo))
        assert r.status == "FAIL"
        assert "not a file" in r.message

    def test_tilde_is_expanded_by_git_not_by_us(self, tmp_path):
        """`--type=path` makes git do the expansion, so we never have to match
        Path.expanduser() against git's behaviour by hand."""
        hooks = Path.home() / ".schist-doctor-tilde-test"
        repo = self._repo(tmp_path, "~/.schist-doctor-tilde-test")
        hooks_dir, configured, error = _effective_hooks_dir(str(repo))
        assert hooks_dir == hooks, hooks_dir
        assert "~" not in str(hooks_dir)
        assert configured == str(hooks)

    def test_last_value_wins_on_a_multivalued_key(self, tmp_path):
        """git honours the last value for a single-valued key, and so must we."""
        import subprocess as sp
        repo = self._repo(tmp_path, "first")
        sp.run(["git", "-C", str(repo), "config", "--add",
                "core.hooksPath", "second"], check=True)
        hooks_dir, _, _err = _effective_hooks_dir(str(repo))
        assert hooks_dir == repo / "second", hooks_dir

    def test_absolute_hooks_path(self, tmp_path):
        hooks = tmp_path / "elsewhere"
        hooks.mkdir()
        (hooks / "post-commit").write_text("#!/bin/sh\n")
        (hooks / "post-commit").chmod(0o755)
        repo = self._repo(tmp_path / "repo", str(hooks))
        r = check_post_commit_hook(str(repo))
        assert r.status == "PASS"
        assert str(hooks) in r.message

    def test_freshness_reads_the_redirected_dir(self, tmp_path):
        """Otherwise it reports the version of a hook that never runs."""
        from schist import sync as sync_mod
        repo = self._repo(tmp_path, "team-hooks")
        real = repo / "team-hooks"
        real.mkdir()
        for name in ("pre-commit", "post-commit"):
            (real / name).write_text(
                f"#!/bin/sh\n# schist-hook-version: {sync_mod.HOOK_VERSION}\n")
            (real / name).chmod(0o755)
        # A stale hook sits at the default path and must be ignored.
        default = repo / ".git" / "hooks"
        default.mkdir(parents=True, exist_ok=True)
        for name in ("pre-commit", "post-commit"):
            (default / name).write_text("#!/bin/sh\n")
        assert check_hooks_freshness(str(repo)).status == "PASS"


class TestCheckHubPreReceiveHook:
    """#538 — the hub's pre-receive hook IS the write ACL. Git ignores a hook
    it cannot execute and CONTINUES, so a dropped exec bit means every push is
    accepted with no identity, scope or rate-limit check. Everything
    #502/#511/#519/#524 built rests on this hook running, and nothing checked
    it."""

    def test_no_hub_path(self):
        assert check_hub_pre_receive_hook(None).status == "SKIP"

    def test_not_a_repo(self, tmp_path):
        assert check_hub_pre_receive_hook(str(tmp_path)).status == "SKIP"

    def test_executable_passes(self, tmp_path):
        hub = _real_bare_hub(tmp_path / "hub.git")
        h = hub / "hooks" / "pre-receive"
        h.write_text("#!/bin/sh\nexec python3 -m schist.pre_receive\n")
        h.chmod(0o755)
        assert check_hub_pre_receive_hook(str(hub)).status == "PASS"

    def test_foreign_hub_owner_does_not_inherit_scanners_git_config(self, tmp_path,
                                                                     monkeypatch):
        """#546: receive-pack uses the hub account, not the account running
        doctor.  An administrator's global hooksPath is not evidence about
        which hook the hub account executes, so a healthy local/default hook
        is WARN rather than silently reported PASS."""
        hub = _real_bare_hub(tmp_path / "hub.git")
        h = hub / "hooks" / "pre-receive"
        h.write_text("#!/bin/sh\nexec python3 -m schist.pre_receive\n")
        h.chmod(0o700)
        scanner_uid = hub.stat().st_uid + 1
        monkeypatch.setattr("schist.doctor.os.geteuid", lambda: scanner_uid)
        r = check_hub_pre_receive_hook(str(hub))
        assert r.status == "WARN", r.message
        assert "hub user's global Git config was not inspected" in r.message

    def test_exec_permission_is_evaluated_for_hub_user_not_scanner(self, tmp_path):
        """A hook private to one account must not be treated as executable by
        an arbitrary administrative scanner (the root false-PASS in #546)."""
        from schist.doctor import _executable_by_user
        hook = tmp_path / "pre-receive"
        hook.write_text("#!/bin/sh\n")
        hook.chmod(0o700)
        owner = hook.stat().st_uid
        assert _executable_by_user(hook, owner)
        assert not _executable_by_user(hook, owner + 1)

    def test_exec_permission_requires_hub_user_to_traverse_hook_directory(self, tmp_path):
        from schist.doctor import _executable_by_user
        private = tmp_path / "private"
        private.mkdir(mode=0o700)
        hook = private / "pre-receive"
        hook.write_text("#!/bin/sh\n")
        hook.chmod(0o755)

        assert _executable_by_user(hook, private.stat().st_uid)
        assert not _executable_by_user(hook, private.stat().st_uid + 1)

    def test_executable_but_EMPTY_is_the_worst_case(self, tmp_path):
        """The exec bit is necessary, not sufficient. The threat list for this
        check — archive restore, scp, container COPY, manual redeploy — causes
        truncation at least as often as mode loss, and truncation is the worse
        half: garbage content fails CLOSED (the shell errors, git reports
        "pre-receive hook declined"), while an empty script exits 0 and the
        push is accepted. Verified on real git: a 0-byte mode-755 pre-receive
        moves the ref."""
        hub = _real_bare_hub(tmp_path / "hub.git")
        h = hub / "hooks" / "pre-receive"
        h.write_text("")
        h.chmod(0o755)
        r = check_hub_pre_receive_hook(str(hub))
        assert r.status == "FAIL"
        assert "EMPTY" in r.message

    def test_executable_but_not_schist_warns(self, tmp_path):
        """Someone else's pre-receive is not schist's ACL. Not a FAIL — a hub
        admin may legitimately chain hooks — but it must not read as PASS."""
        hub = _real_bare_hub(tmp_path / "hub.git")
        h = hub / "hooks" / "pre-receive"
        h.write_text("#!/bin/sh\n# some other team's hook\nexit 0\n")
        h.chmod(0o755)
        r = check_hub_pre_receive_hook(str(hub))
        assert r.status == "WARN"
        assert "pre_receive" in r.message

    def test_hub_honours_core_hookspath(self, tmp_path):
        """The hub resolves through the same `rev-parse --git-path hooks` call
        as the spoke, so a redirected hub is found rather than reported
        missing."""
        import subprocess as sp
        hub = _real_bare_hub(tmp_path / "hub.git")
        elsewhere = tmp_path / "hub-hooks"
        elsewhere.mkdir()
        sp.run(["git", "--git-dir", str(hub), "config",
                "core.hooksPath", str(elsewhere)], check=True)
        h = elsewhere / "pre-receive"
        h.write_text("#!/bin/sh\nexec python3 -m schist.pre_receive\n")
        h.chmod(0o755)
        r = check_hub_pre_receive_hook(str(hub))
        assert r.status == "PASS", r.message
        assert str(elsewhere) in r.message

    def test_redirected_hub_with_no_hook_there_fails(self, tmp_path):
        """#554: the PASS side of the hub's core.hooksPath handling was
        covered, the FAIL side was not — and the FAIL side is the dangerous
        one. A hub redirected at a directory with no pre-receive in it has no
        ACL, even though a perfectly good hook still sits at <repo>/hooks."""
        import subprocess as sp
        hub = _real_bare_hub(tmp_path / "hub.git")
        good = hub / "hooks" / "pre-receive"
        good.write_text("#!/bin/sh\nexec python3 -m schist.pre_receive\n")
        good.chmod(0o755)
        elsewhere = tmp_path / "hub-hooks"
        elsewhere.mkdir()
        sp.run(["git", "--git-dir", str(hub), "config",
                "core.hooksPath", str(elsewhere)], check=True)
        r = check_hub_pre_receive_hook(str(hub))
        assert r.status == "FAIL", r.message
        assert "NO ACL" in r.message
        assert str(elsewhere) in r.message
        # #553: the remedy must not name `hooks reinstall`, which writes only
        # pre/post-commit and hard-exits on a bare repo.
        assert "hooks reinstall" not in (r.fix or "")
        assert str(elsewhere) in (r.fix or "")

    def test_hub_remedy_never_recommends_the_spoke_command(self, tmp_path):
        """#553: `hooks reinstall` writes pre-commit and post-commit only, and
        hard-exits with "not a git repository" when <path>/.git is absent —
        true of every bare hub. So the old remedy named a command that errors
        out immediately and would not have helped if it ran. There is no
        hub-hook reinstall command at all; the hook is written once by
        `schist init --hub`."""
        hub = _real_bare_hub(tmp_path / "hub.git")
        for stale in (hub / "hooks").glob("pre-receive*"):
            stale.unlink()
        r = check_hub_pre_receive_hook(str(hub))
        assert r.status == "FAIL"
        assert "hooks reinstall" not in (r.fix or ""), r.fix
        assert "--vault" not in (r.fix or ""), r.fix
        assert "schist init --hub" in (r.fix or ""), r.fix

    def test_unreadable_repo_is_not_reported_as_healthy(self, tmp_path):
        """`git config --get` exits 1 for "unset" and 128 for "I cannot read
        this repo" — a non-repo, an unreadable config, safe.directory
        ownership. Collapsing those into "unset" made the check fall back to
        the default path, find a hook and report PASS. For a check whose job
        is to say whether the ACL is live, "I don't know" must not be PASS."""
        hub = _real_bare_hub(tmp_path / "hub.git")
        h = hub / "hooks" / "pre-receive"
        h.write_text("#!/bin/sh\nexec python3 -m schist.pre_receive\n")
        h.chmod(0o755)
        (hub / "config").chmod(0o000)
        try:
            if os.access(hub / "config", os.R_OK):  # pragma: no cover - root ignores mode bits
                pytest.skip("running as root: chmod 000 does not make the config unreadable")
            r = check_hub_pre_receive_hook(str(hub))
        finally:
            (hub / "config").chmod(0o644)
        assert r.status == "FAIL"
        assert "cannot determine" in r.message

    def test_not_executable_is_a_total_bypass(self, tmp_path):
        import os
        hub = _real_bare_hub(tmp_path / "hub.git")
        h = hub / "hooks" / "pre-receive"
        h.write_text("#!/bin/sh\nexit 1\n")
        h.chmod(0o644)
        if os.access(h, os.X_OK):  # pragma: no cover - root ignores mode bits
            import pytest as _pytest
            _pytest.skip("running as root: mode bits don't gate os.access")
        r = check_hub_pre_receive_hook(str(hub))
        assert r.status == "FAIL"
        assert "not executable" in r.message
        assert "NO ACL" in r.message

    def test_missing_is_also_a_bypass(self, tmp_path):
        hub = _real_bare_hub(tmp_path / "hub.git")
        r = check_hub_pre_receive_hook(str(hub))
        assert r.status == "FAIL"
        assert "NO ACL" in r.message


class TestCheckHooksFreshness:
    """Issue #103 — detect spokes still running an older hook template so
    fixes to the secret regex actually reach existing installations.

    NOTE: this check's core.hooksPath redirect behaviour is covered in
    TestHookChecksRespectHooksPath — `test_freshness_reads_the_redirected_dir`
    (reads the directory git actually uses) and
    `test_stale_fix_names_the_hook_that_is_actually_stale` (the remedy under a
    redirect). They live there because they share that class's redirect
    fixture; noted here because reading only this class made the coverage look
    missing (#549).
    """

    def _install_hook(self, vault: Path, name: str, body: str) -> None:
        hooks = vault / ".git" / "hooks"
        hooks.mkdir(parents=True, exist_ok=True)
        (hooks / name).write_text(body)

    def test_no_path(self):
        r = check_hooks_freshness(None)
        assert r.status == "SKIP"

    def test_not_a_git_repo(self, tmp_path):
        r = check_hooks_freshness(str(tmp_path))
        assert r.status == "SKIP"

    def test_current_versions_pass(self, tmp_path):
        _real_repo(tmp_path)
        self._install_hook(tmp_path, "pre-commit", PRE_COMMIT_HOOK)
        self._install_hook(tmp_path, "post-commit", POST_COMMIT_HOOK)
        r = check_hooks_freshness(str(tmp_path))
        assert r.status == "PASS"
        assert f"v{HOOK_VERSION}" in r.message

    def test_legacy_unversioned_hook_warns(self, tmp_path):
        """A spoke init'd before HOOK_VERSION was introduced has no marker —
        must surface as stale so the user knows to reinstall."""
        _real_repo(tmp_path)
        self._install_hook(tmp_path, "pre-commit",
                           "#!/bin/sh\n# legacy hook with no version marker\nexit 0\n")
        self._install_hook(tmp_path, "post-commit", POST_COMMIT_HOOK)
        r = check_hooks_freshness(str(tmp_path))
        assert r.status == "WARN"
        assert "legacy" in r.message
        assert r.fix is not None
        assert "hooks reinstall" in r.fix

    def test_old_versioned_hook_warns(self, tmp_path):
        _real_repo(tmp_path)
        self._install_hook(tmp_path, "pre-commit",
                           "#!/bin/sh\n# schist-hook-version: 1\nexit 0\n")
        self._install_hook(tmp_path, "post-commit", POST_COMMIT_HOOK)
        r = check_hooks_freshness(str(tmp_path))
        assert r.status == "WARN"
        assert "v1" in r.message
        assert f"v{HOOK_VERSION}" in r.message

    def test_pinned_marker_silences_warning(self, tmp_path):
        """User who customized their hook can opt out with `pinned`."""
        _real_repo(tmp_path)
        self._install_hook(tmp_path, "pre-commit",
                           "#!/bin/sh\n# schist-hook-version: pinned\n# my custom patterns\nexit 0\n")
        self._install_hook(tmp_path, "post-commit", POST_COMMIT_HOOK)
        r = check_hooks_freshness(str(tmp_path))
        assert r.status == "PASS"
        assert "pinned" in r.message


class TestCheckHooksPath:
    """Issue #40 — warn when core.hooksPath redirects git away from
    .git/hooks/ so schist's installed hooks are silently bypassed."""

    def test_no_path(self):
        r = check_hooks_path(None)
        assert r.status == "SKIP"

    def test_unset_returns_pass(self, tmp_path):
        # Init a fresh repo with no core.hooksPath set.
        subprocess.run(["git", "init", str(tmp_path)], check=True,
                       capture_output=True)
        r = check_hooks_path(str(tmp_path))
        assert r.status == "PASS"
        assert r.label == "Hooks path"

    def test_pass_names_the_real_hooks_dir_of_a_gitfile_vault(self, tmp_path):
        """#675: with `.git` a pointer file, `.git/hooks/` does not exist, so
        the PASS message must name the directory git actually resolves."""
        vault = tmp_path / "vault"
        git_dir = tmp_path / "separate.git"
        subprocess.run(
            ["git", "init", "-q", "--separate-git-dir", str(git_dir), str(vault)],
            check=True, capture_output=True,
        )
        assert (vault / ".git").is_file()
        r = check_hooks_path(str(vault))
        assert r.status == "PASS"
        assert str(git_dir.resolve() / "hooks") in r.message
        assert str(vault / ".git" / "hooks") not in r.message

    def test_set_returns_warn(self, tmp_path):
        """When core.hooksPath is set to a non-default value, the schist
        hooks at .git/hooks/ are bypassed — warn loudly."""
        subprocess.run(["git", "init", str(tmp_path)], check=True,
                       capture_output=True)
        subprocess.run(
            ["git", "-C", str(tmp_path), "config", "core.hooksPath", "/tmp/elsewhere"],
            check=True, capture_output=True,
        )
        r = check_hooks_path(str(tmp_path))
        assert r.status == "WARN"
        assert "core.hooksPath" in r.message
        assert "/tmp/elsewhere" in r.message
        assert r.fix is not None

    def test_not_a_git_repo(self, tmp_path):
        """If the vault path isn't a git repo at all, SKIP (other doctor
        checks will FAIL appropriately for the missing .git/)."""
        r = check_hooks_path(str(tmp_path))
        assert r.status == "SKIP"


class TestCheckRootGitignore:
    """Issue #362 — hubs seeded before #309 never gain the root .gitignore
    that excludes .schist/, so a broad `git add` in any working copy can
    commit the SQLite index. WARN (never FAIL): retrofitted spokes are
    already covered per-clone by .git/info/exclude (#354)."""

    def _vault(self, tmp_path: Path) -> Path:
        (tmp_path / ".git").mkdir()
        return tmp_path

    def test_no_path(self):
        r = check_root_gitignore(None)
        assert r.status == "SKIP"

    def test_not_a_git_repo(self, tmp_path):
        r = check_root_gitignore(str(tmp_path))
        assert r.status == "SKIP"

    def test_missing_gitignore_warns(self, tmp_path):
        vault = self._vault(tmp_path)
        r = check_root_gitignore(str(vault))
        assert r.status == "WARN"
        assert r.label == "Root .gitignore"
        # The warning must state the expected line.
        assert ".schist/" in r.message
        assert r.fix is not None
        assert ".schist/" in r.fix

    def test_gitignore_without_schist_line_warns(self, tmp_path):
        vault = self._vault(tmp_path)
        (vault / ".gitignore").write_text("*.pyc\nnode_modules/\n")
        r = check_root_gitignore(str(vault))
        assert r.status == "WARN"
        assert ".schist/" in r.message
        assert r.fix is not None

    def test_gitignore_with_schist_line_passes(self, tmp_path):
        vault = self._vault(tmp_path)
        # The exact content _build_seed_vault writes (sync.py).
        (vault / ".gitignore").write_text(".schist/\n")
        r = check_root_gitignore(str(vault))
        assert r.status == "PASS"

    @pytest.mark.parametrize("line", [".schist", "/.schist/", "/.schist",
                                      "  .schist/  "])
    def test_equivalent_ignore_forms_pass(self, tmp_path, line):
        vault = self._vault(tmp_path)
        (vault / ".gitignore").write_text(f"*.pyc\n{line}\n")
        r = check_root_gitignore(str(vault))
        assert r.status == "PASS"

    @pytest.mark.parametrize("line", [
        "# .schist/",       # comment, not a pattern
        "!.schist/",        # negation re-INCLUDES it
        ".schist/schist.db",  # narrower than the whole dir
        "notes/.schist/",   # different path
    ])
    def test_lookalike_lines_still_warn(self, tmp_path, line):
        vault = self._vault(tmp_path)
        (vault / ".gitignore").write_text(f"{line}\n")
        r = check_root_gitignore(str(vault))
        assert r.status == "WARN"


class TestCheckIngestAvailable:
    def test_no_path(self):
        r = check_ingest_available(None)
        assert r.status == "SKIP"

    def test_on_path(self, tmp_path):
        with patch("shutil.which", return_value="/usr/bin/schist-ingest"):
            r = check_ingest_available(str(tmp_path))
            assert r.status == "PASS"

    def test_env_var(self, tmp_path):
        script = tmp_path / "my-ingest.py"
        script.write_text("#!/usr/bin/env python3\n")
        with patch.dict(os.environ, {"SCHIST_INGEST_SCRIPT": str(script)}):
            r = check_ingest_available(str(tmp_path))
            assert r.status == "PASS"

    def test_not_found(self, tmp_path):
        with patch("shutil.which", return_value=None):
            with patch.dict(os.environ, {"SCHIST_INGEST_SCRIPT": ""}, clear=False):
                r = check_ingest_available(str(tmp_path))
                assert r.status == "FAIL"


class TestCheckIngestAvailableStaleHandCopy:
    """Hand-provisioned `.schist/ingest.py` copies must be refreshed alongside
    slice B (#130 D3). A pre-contract copy re-stamps the old user_version
    after every commit while readers expect the new one — a silent
    rebuild-on-every-read ping-pong with no error anywhere. doctor is the
    only surface that can see it coming."""

    def _cli_schist_dir(self) -> Path:
        import schist.ingest

        return Path(schist.ingest.__file__).parent

    def _vault_with_copy(self, tmp_path: Path, *, with_sibling: bool,
                         script_text: str | None = None) -> Path:
        dot = tmp_path / ".schist"
        dot.mkdir(parents=True)
        src = self._cli_schist_dir()
        if script_text is None:
            (dot / "ingest.py").write_text((src / "ingest.py").read_text())
        else:
            (dot / "ingest.py").write_text(script_text)
        if with_sibling:
            (dot / "index_contract.py").write_text(
                (src / "index_contract.py").read_text()
            )
        return tmp_path

    def test_pass_when_copy_is_current(self, tmp_path):
        vault = self._vault_with_copy(tmp_path, with_sibling=True)
        with patch.dict(os.environ, {"SCHIST_INGEST_SCRIPT": ""}, clear=False):
            r = check_ingest_available(str(vault))
        assert r.status == "PASS", r.message

    def test_warn_when_sibling_index_contract_missing(self, tmp_path):
        vault = self._vault_with_copy(tmp_path, with_sibling=False)
        with patch.dict(os.environ, {"SCHIST_INGEST_SCRIPT": ""}, clear=False):
            r = check_ingest_available(str(vault))
        assert r.status == "WARN"
        assert "index_contract.py" in r.message
        assert r.fix is not None and "Refresh" in r.fix

    def test_warn_when_copy_stamps_hardcoded_version_one(self, tmp_path):
        pre_slice_b = (
            "#!/usr/bin/env python3\n"
            "def _ingest_into(conn):\n"
            "    conn.execute('PRAGMA user_version = 0')\n"
            "    conn.execute('PRAGMA user_version = 1')\n"
        )
        vault = self._vault_with_copy(
            tmp_path, with_sibling=True, script_text=pre_slice_b
        )
        with patch.dict(os.environ, {"SCHIST_INGEST_SCRIPT": ""}, clear=False):
            r = check_ingest_available(str(vault))
        assert r.status == "WARN"
        assert "user_version=1" in r.message

    def test_warn_when_sibling_index_contract_declares_stale_version(self, tmp_path):
        """#357: a sibling that EXISTS but declares an old schemaVersion is
        the same rebuild-loop trigger as a missing sibling — the hook copy
        restamps the old version after every commit while installed readers
        expect the new one. The presence check alone gave a false PASS."""
        vault = self._vault_with_copy(tmp_path, with_sibling=True)
        sibling = tmp_path / ".schist" / "index_contract.py"
        current = sibling.read_text()
        assert "'schemaVersion': 1," in current  # fixture guard: bump me on v2
        sibling.write_text(
            current.replace("'schemaVersion': 1,", "'schemaVersion': 999,")
        )
        with patch.dict(os.environ, {"SCHIST_INGEST_SCRIPT": ""}, clear=False):
            r = check_ingest_available(str(vault))
        assert r.status == "WARN"
        assert "declares schema v999" in r.message
        assert r.fix is not None and "Refresh" in r.fix

    def test_warn_when_sibling_declares_stale_version_double_quoted(self, tmp_path):
        """#380: the version-literal scan matched only single quotes, so a
        hand-edited sibling with a double-quoted literal sailed past the
        #357 check entirely."""
        vault = self._vault_with_copy(tmp_path, with_sibling=True)
        sibling = tmp_path / ".schist" / "index_contract.py"
        current = sibling.read_text()
        assert "'schemaVersion': 1," in current  # fixture guard: bump me on v2
        sibling.write_text(
            current.replace("'schemaVersion': 1,", '"schemaVersion": 999,')
        )
        with patch.dict(os.environ, {"SCHIST_INGEST_SCRIPT": ""}, clear=False):
            r = check_ingest_available(str(vault))
        assert r.status == "WARN"
        assert "declares schema v999" in r.message

    def test_warn_when_sibling_version_is_undeterminable(self, tmp_path):
        """#380: no version literal at all was treated as no-issue — a
        rewritten/truncated sibling passed while the runtime stamped
        something doctor never saw."""
        vault = self._vault_with_copy(tmp_path, with_sibling=True)
        sibling = tmp_path / ".schist" / "index_contract.py"
        current = sibling.read_text()
        sibling.write_text(
            current.replace("'schemaVersion': 1,", "'somethingElse': 1,")
        )
        with patch.dict(os.environ, {"SCHIST_INGEST_SCRIPT": ""}, clear=False):
            r = check_ingest_available(str(vault))
        assert r.status == "WARN"
        assert "cannot determine" in r.message

    def test_warn_when_354_window_copy_lacks_env_utils_sibling(self, tmp_path):
        """#369: the #354 revision of ingest.py imports env_utils with no
        inline fallback — without an env_utils.py sibling the post-commit
        hook dies with ModuleNotFoundError on every commit, and doctor said
        PASS throughout."""
        window_copy = (
            "#!/usr/bin/env python3\n"
            "try:\n"
            "    from .env_utils import env_flag\n"
            "except ImportError:\n"
            "    from env_utils import env_flag\n"
            "from index_contract import INDEX_SCHEMA_VERSION\n"
        )
        vault = self._vault_with_copy(
            tmp_path, with_sibling=True, script_text=window_copy
        )
        with patch.dict(os.environ, {"SCHIST_INGEST_SCRIPT": ""}, clear=False):
            r = check_ingest_available(str(vault))
        assert r.status == "WARN"
        assert "env_utils" in r.message
        assert r.fix is not None and "env_utils.py" in r.fix

    def test_pass_when_354_window_copy_has_env_utils_sibling(self, tmp_path):
        """The #354-window copy WITH the env_utils.py sibling works — no WARN."""
        from schist.ingest import CONNECTIONS_RULE_VERSION

        window_copy = (
            "#!/usr/bin/env python3\n"
            "try:\n"
            "    from .env_utils import env_flag\n"
            "except ImportError:\n"
            "    from env_utils import env_flag\n"
            "from index_contract import INDEX_SCHEMA_VERSION\n"
            # Keeps this case about env_utils, not the connection rule.
            f"CONNECTIONS_RULE_VERSION = {CONNECTIONS_RULE_VERSION}\n"
        )
        vault = self._vault_with_copy(
            tmp_path, with_sibling=True, script_text=window_copy
        )
        src = self._cli_schist_dir()
        (tmp_path / ".schist" / "env_utils.py").write_text(
            (src / "env_utils.py").read_text()
        )
        with patch.dict(os.environ, {"SCHIST_INGEST_SCRIPT": ""}, clear=False):
            r = check_ingest_available(str(vault))
        assert r.status == "PASS", r.message

    def test_warn_when_copy_has_no_connections_rule_version(self, tmp_path):
        """A copy from before the exact, fence-aware ## Connections rule has
        no CONNECTIONS_RULE_VERSION and indexes edges the CLI and MCP server
        no longer write or see."""
        vault = self._vault_with_copy(tmp_path, with_sibling=True)
        script = tmp_path / ".schist" / "ingest.py"
        text = script.read_text()
        assert "\nCONNECTIONS_RULE_VERSION = " in text  # fixture guard
        script.write_text(text.replace("\nCONNECTIONS_RULE_VERSION = ", "\nOTHER_VERSION = "))
        with patch.dict(os.environ, {"SCHIST_INGEST_SCRIPT": ""}, clear=False):
            r = check_ingest_available(str(vault))
        assert r.status == "WARN"
        assert "has no CONNECTIONS_RULE_VERSION" in r.message
        assert "refresh the hook copy" in r.message

    def test_warn_when_copy_has_older_connections_rule_version(self, tmp_path):
        import re as _re

        vault = self._vault_with_copy(tmp_path, with_sibling=True)
        script = tmp_path / ".schist" / "ingest.py"
        text, n = _re.subn(
            r"^CONNECTIONS_RULE_VERSION = \d+", "CONNECTIONS_RULE_VERSION = 1",
            script.read_text(), flags=_re.MULTILINE,
        )
        assert n == 1
        script.write_text(text)
        with patch.dict(os.environ, {"SCHIST_INGEST_SCRIPT": ""}, clear=False):
            r = check_ingest_available(str(vault))
        assert r.status == "WARN"
        assert "rule v1" in r.message

    def test_warn_when_copy_has_newer_connections_rule_version(self, tmp_path):
        """A copy from a later schist reads a rule this CLI does not."""
        import re as _re

        from schist.ingest import CONNECTIONS_RULE_VERSION

        newer = CONNECTIONS_RULE_VERSION + 1
        vault = self._vault_with_copy(tmp_path, with_sibling=True)
        script = tmp_path / ".schist" / "ingest.py"
        text, n = _re.subn(
            r"^CONNECTIONS_RULE_VERSION = \d+", f"CONNECTIONS_RULE_VERSION = {newer}",
            script.read_text(), flags=_re.MULTILINE,
        )
        assert n == 1
        script.write_text(text)
        with patch.dict(os.environ, {"SCHIST_INGEST_SCRIPT": ""}, clear=False):
            r = check_ingest_available(str(vault))
        assert r.status == "WARN"
        assert f"rule v{newer}" in r.message

    def test_pass_when_current_copy_lacks_env_utils_sibling(self, tmp_path):
        """The CURRENT ingest.py defines the env_flag fallback inline, so a
        copy without the env_utils.py sibling is self-contained — doctor must
        not nag deployments that don't need the file."""
        vault = self._vault_with_copy(tmp_path, with_sibling=True)
        assert not (tmp_path / ".schist" / "env_utils.py").exists()
        with patch.dict(os.environ, {"SCHIST_INGEST_SCRIPT": ""}, clear=False):
            r = check_ingest_available(str(vault))
        assert r.status == "PASS", r.message


class TestCheckSpoke:
    def test_no_path(self):
        r = check_spoke(None)
        assert r.status == "SKIP"

    def test_not_spoke(self, tmp_path):
        r = check_spoke(str(tmp_path))
        assert r.status == "SKIP"

    def test_valid_spoke(self, tmp_path):
        spoke_dir = tmp_path / ".schist"
        spoke_dir.mkdir()
        spoke_dir.mkdir(parents=True, exist_ok=True)
        (spoke_dir / "spoke.yaml").write_text(yaml.dump({
            "hub": "https://github.com/test/repo.git",
            "identity": "test",
            "scope": "research/test",
        }))
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=""
            )
            r = check_spoke(str(tmp_path))
            assert r.status == "PASS"

    def _spoke(self, tmp_path, hub):
        spoke_dir = tmp_path / ".schist"
        spoke_dir.mkdir()
        (spoke_dir / "spoke.yaml").write_text(yaml.dump(
            {"hub": str(hub), "identity": "test", "scope": "research/test"}))

    def test_hub_that_refuses_ls_remote_is_not_reported_reachable(self, tmp_path):
        """#709: ls-remote's exit code was never checked, so a hub that failed
        fast (no such repo, auth refused) still read as "hub reachable"."""
        self._spoke(tmp_path, tmp_path / "no-such-hub.git")
        r = check_spoke(str(tmp_path))
        assert r.status == "WARN"
        assert "reachable" not in r.message.replace("unreachable", "")

    def test_reachable_hub_with_a_non_utf8_ref_name_is_reachable(self, tmp_path):
        """ls-remote output is not used, so bytes that are not UTF-8 in a ref
        name must not turn a reachable hub into a "hub error" WARN."""
        hub = tmp_path / "hub.git"
        subprocess.run(["git", "init", "-q", "--bare", str(hub)], check=True)
        work = tmp_path / "work"
        subprocess.run(["git", "init", "-q", str(work)], check=True)
        for args in (["config", "user.email", "t@example.com"], ["config", "user.name", "t"],
                     ["commit", "-q", "--allow-empty", "-m", "seed"]):
            subprocess.run(["git", *args], cwd=work, check=True)
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=work, capture_output=True,
                             text=True, check=True).stdout.strip()
        subprocess.run(["git", "push", "-q", str(hub), "HEAD:refs/heads/main"], cwd=work, check=True)
        heads = os.fsencode(str(hub / "refs" / "heads"))
        try:
            with open(heads + b"/caf\xe9", "w") as f:
                f.write(sha + "\n")
        except OSError:
            pytest.skip("filesystem rejects names that are not UTF-8")
        self._spoke(tmp_path, hub)
        r = check_spoke(str(tmp_path))
        assert r.status == "PASS", r.message

    def test_hub_timeout(self, tmp_path):
        spoke_dir = tmp_path / ".schist"
        spoke_dir.mkdir()
        (spoke_dir / "spoke.yaml").write_text(yaml.dump({
            "hub": "https://github.com/test/repo.git",
            "identity": "test",
            "scope": "research/test",
        }))
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="git", timeout=10)):
            r = check_spoke(str(tmp_path))
            assert r.status == "WARN"


class TestCheckSpokeIdentityEnv:
    def test_no_path(self):
        r = check_spoke_identity_env(None)
        assert r.status == "SKIP"

    def test_not_spoke(self, tmp_path):
        r = check_spoke_identity_env(str(tmp_path))
        assert r.status == "SKIP"

    def test_fails_on_spoke_without_identity_env(self, tmp_path, monkeypatch):
        spoke_dir = tmp_path / ".schist"
        spoke_dir.mkdir()
        (spoke_dir / "spoke.yaml").write_text(yaml.dump({
            "hub": "file:///fake",
            "identity": "dragonfly",
            "scope": "global",
        }))
        monkeypatch.delenv("SCHIST_IDENTITY", raising=False)
        monkeypatch.delenv("GL_USER", raising=False)

        r = check_spoke_identity_env(str(tmp_path))

        assert r.status == "FAIL"
        assert "hub pushes will be rejected" in r.message
        assert r.fix and "SCHIST_IDENTITY" in r.fix and "GL_USER" in r.fix

    def test_passes_with_schist_identity(self, tmp_path, monkeypatch):
        spoke_dir = tmp_path / ".schist"
        spoke_dir.mkdir()
        (spoke_dir / "spoke.yaml").write_text(yaml.dump({
            "hub": "file:///fake",
            "identity": "dragonfly",
            "scope": "global",
        }))
        monkeypatch.setenv("SCHIST_IDENTITY", "dragonfly")
        monkeypatch.delenv("GL_USER", raising=False)

        r = check_spoke_identity_env(str(tmp_path))

        assert r.status == "PASS"
        assert "dragonfly" in r.message

    def test_empty_schist_identity_falls_through_to_gl_user(self, tmp_path, monkeypatch):
        spoke_dir = tmp_path / ".schist"
        spoke_dir.mkdir()
        (spoke_dir / "spoke.yaml").write_text(yaml.dump({
            "hub": "file:///fake",
            "identity": "gitolite-user",
            "scope": "global",
        }))
        monkeypatch.setenv("SCHIST_IDENTITY", "")
        monkeypatch.setenv("GL_USER", "gitolite-user")

        r = check_spoke_identity_env(str(tmp_path))

        assert r.status == "PASS"
        assert "gitolite-user" in r.message


class TestCheckMcpConfig:
    def test_found_in_claude_code_user_config(self, tmp_path, monkeypatch):
        """Claude Code (the active product) stores user-scope MCP servers in
        ~/.claude.json — distinct from Claude Desktop's ~/.claude/settings.json.
        """
        fake_mcp = tmp_path / "fake-mcp" / "dist" / "index.js"
        fake_mcp.parent.mkdir(parents=True)
        fake_mcp.write_text("// stub\n")
        (tmp_path / ".claude.json").write_text(json.dumps({
            "mcpServers": {"schist": {"command": "node", "args": [str(fake_mcp)]}}
        }))
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        # Patch auto-detect so sub-check 3 doesn't fire for a stale fake path.
        with patch("schist.doctor._auto_detect_mcp_path", return_value=None):
            r = check_mcp_config(None)
        assert r.status == "PASS"
        assert ".claude.json" in r.message

    def test_found_in_claude_desktop_settings(self, tmp_path, monkeypatch):
        fake_mcp = tmp_path / "fake-mcp" / "dist" / "index.js"
        fake_mcp.parent.mkdir(parents=True)
        fake_mcp.write_text("// stub\n")
        (tmp_path / ".claude").mkdir()
        (tmp_path / ".claude" / "settings.json").write_text(json.dumps({
            "mcpServers": {"schist": {"command": "node", "args": [str(fake_mcp)]}}
        }))
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        # Patch auto-detect so sub-check 3 doesn't fire for a stale fake path.
        with patch("schist.doctor._auto_detect_mcp_path", return_value=None):
            r = check_mcp_config(None)
        assert r.status == "PASS"

    # --- OpenCode V2 global config (#851) ----------------------------------
    # `mcp.servers` is the V2 shape (per-entry `command` list, `environment`
    # block); the normalization makes every downstream argument- and
    # env-based sub-check read the entry unmodified.

    @staticmethod
    def _write_opencode_config(home, servers, xdg=None):
        """Write a V2-shaped OpenCode config; XDG_CONFIG_HOME must be
        unset (or pointing at xdg) when the test runs."""
        base = (home / xdg) if xdg else home / ".config"
        path = base / "opencode" / "opencode.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"mcp": {"servers": servers}}))
        return path

    def test_found_in_opencode_global_config(self, tmp_path, monkeypatch):
        fake_mcp = tmp_path / "fake-mcp" / "dist" / "index.js"
        fake_mcp.parent.mkdir(parents=True)
        fake_mcp.write_text("// stub\n")
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        self._write_opencode_config(tmp_path, {"schist": {
            "type": "local",
            "command": ["node", str(fake_mcp)],
            "environment": {"SCHIST_VAULT_PATH": "/srv/vault"},
        }})
        with patch("schist.doctor._auto_detect_mcp_path", return_value=None):
            r = check_mcp_config(None)
        assert r.status == "PASS", r
        assert "opencode.json" in r.message

    def test_opencode_config_found_under_xdg_config_home(
        self, tmp_path, monkeypatch
    ):
        fake_mcp = tmp_path / "fake-mcp" / "dist" / "index.js"
        fake_mcp.parent.mkdir(parents=True)
        fake_mcp.write_text("// stub\n")
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        self._write_opencode_config(tmp_path, {"schist": {
            "type": "local",
            "command": ["node", str(fake_mcp)],
            "environment": {},
        }}, xdg="xdg")
        with patch("schist.doctor._auto_detect_mcp_path", return_value=None):
            r = check_mcp_config(None)
        assert r.status == "PASS", r

    def test_opencode_v1_shaped_mcp_block_still_found(
        self, tmp_path, monkeypatch
    ):
        """The deprecated compat spelling (names directly under `mcp`) is
        still read, so a machine migrated from V1 does not report green with
        an unvalidated config."""
        fake_mcp = tmp_path / "fake-mcp" / "dist" / "index.js"
        fake_mcp.parent.mkdir(parents=True)
        fake_mcp.write_text("// stub\n")
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        path = tmp_path / ".config" / "opencode" / "opencode.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"mcp": {"schist": {
            "type": "local",
            "command": ["node", str(fake_mcp)],
            "environment": {},
        }}}))
        with patch("schist.doctor._auto_detect_mcp_path", return_value=None):
            r = check_mcp_config(None)
        assert r.status == "PASS", r

    def test_opencode_disabled_schist_entry_warns_as_absent(
        self, tmp_path, monkeypatch
    ):
        """A disabled entry is never started by the client, so it must not
        satisfy the MCP check (mirrors the V1 `enabled: false` rule)."""
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        self._write_opencode_config(tmp_path, {"schist": {
            "type": "local",
            "command": ["node", str(tmp_path / "missing.js")],
            "environment": {},
            "disabled": True,
        }})
        r = check_mcp_config(None)
        assert r.status == "WARN", r
        assert "no schist entry found" in r.message

    def test_opencode_enabled_false_schist_entry_warns_as_absent(
        self, tmp_path, monkeypatch
    ):
        """The older `enabled: false` spelling leaves an entry unstarted too:
        the MCP check must not validate it (the Vault access audit already
        skips it)."""
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        path = tmp_path / ".config" / "opencode" / "opencode.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"mcp": {"schist": {
            "type": "local",
            "command": ["node", str(tmp_path / "missing.js")],
            "enabled": False,
        }}}))
        r = check_mcp_config(None)
        assert r.status == "WARN", r
        assert "no schist entry found" in r.message

    def test_opencode_entry_reaches_the_alignment_checks(
        self, tmp_path, monkeypatch
    ):
        """check_mcp_schema_alignment, check_mcp_vocab_alignment and
        check_mcp_connections_rule read their entry through
        `_mcp_config_entry`: an OpenCode-only machine must be seen there,
        in the shape the checks read (`command` a program, `args` the rest)."""
        from schist.doctor import _mcp_config_entry
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        self._write_opencode_config(tmp_path, {
            "off": {"type": "local", "disabled": True,
                    "command": ["node", "/x/schist/mcp-server/dist/index.js"]},
            "schist": {"type": "local",
                       "command": ["node", "/y/mcp-server/dist/index.js"],
                       "environment": {"SCHIST_VAULT_PATH": "/srv/vault"}},
        })
        entry = _mcp_config_entry(None)
        assert entry is not None
        assert entry["command"] == "node"
        assert entry["args"] == ["/y/mcp-server/dist/index.js"]

    def test_not_found(self, tmp_path, monkeypatch):
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_mcp_config(None)
        assert r.status == "WARN"

    # --- Non-dict / null JSON hardening (#437, #441) ------------------------
    # run_doctor has no per-check exception shield, so any of these valid-JSON
    # but wrong-shape settings files would otherwise abort the entire doctor
    # run with a raw traceback. Each must return a CheckResult, never raise.

    @pytest.mark.parametrize("raw", ["null", "[]", '"a-string"', "42"])
    def test_top_level_non_dict_json_returns_warn_not_crash(
        self, tmp_path, monkeypatch, raw
    ):
        """#437: a settings file whose top-level JSON isn't a dict."""
        (tmp_path / ".claude.json").write_text(raw)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_mcp_config(None)
        assert r.status == "WARN"
        assert "no schist entry found" in r.message

    def test_null_mcpservers_returns_warn_not_crash(self, tmp_path, monkeypatch):
        """#441 scenario A: `{"mcpServers": null}` — key present, value null."""
        (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": None}))
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_mcp_config(None)
        assert r.status == "WARN"
        assert "no schist entry found" in r.message

    def test_null_schist_entry_returns_warn_not_crash(self, tmp_path, monkeypatch):
        """#441 scenario B: `{"mcpServers": {"schist": null}}` — null entry."""
        (tmp_path / ".claude.json").write_text(
            json.dumps({"mcpServers": {"schist": None}})
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_mcp_config(None)
        assert r.status == "WARN"
        assert "not a JSON object" in r.message

    def test_null_non_schist_entry_returns_warn_not_crash(
        self, tmp_path, monkeypatch
    ):
        """#441 scenario B': a null value under a non-schist server name must
        not crash the fallback scan over `servers.items()`."""
        (tmp_path / ".claude.json").write_text(
            json.dumps({"mcpServers": {"other-server": None}})
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_mcp_config(None)
        assert r.status == "WARN"
        assert "no schist entry found" in r.message

    def test_null_schist_entry_in_cursor_fallback_returns_warn(
        self, tmp_path, monkeypatch
    ):
        """The Cursor fallback path shares the `located` unpack, so a null
        schist entry there must also WARN, not crash."""
        (tmp_path / ".cursor").mkdir()
        (tmp_path / ".cursor" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"schist": None}})
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_mcp_config(None)
        assert r.status == "WARN"
        assert "not a JSON object" in r.message

    @pytest.mark.parametrize(
        "raw",
        [
            "null",
            "[]",
            '{"mcpServers": null}',
            '{"mcpServers": {"schist": null}}',
            '{"mcpServers": {"other": null}}',
        ],
    )
    def test_mcp_dist_dir_from_config_survives_bad_shapes(
        self, tmp_path, monkeypatch, raw
    ):
        """#441: the schema/vocab-alignment helper reads the same configs under
        run_doctor's unshielded loop — it must return None, never raise."""
        (tmp_path / ".claude.json").write_text(raw)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        assert _mcp_dist_dir_from_config(None) is None

    # --- Leaf-field type hardening (args / env inside a well-formed entry) ---
    # A dict entry can still carry a non-list `args` or non-dict `env`; the
    # container guards don't cover those, and args[0] / `for a in args` /
    # env.get would still crash the unshielded doctor loop.

    @pytest.mark.parametrize("bad_args", [42, True, {"a": 1}, "string"])
    def test_schist_entry_non_list_args_returns_warn_not_crash(
        self, tmp_path, monkeypatch, bad_args
    ):
        (tmp_path / ".claude.json").write_text(
            json.dumps({"mcpServers": {"schist": {"args": bad_args}}})
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        with patch("schist.doctor._auto_detect_mcp_path", return_value=None):
            r = check_mcp_config(None)
        assert r.status == "WARN"
        assert "no args[0]" in r.message

    @pytest.mark.parametrize("bad_args", [None, 42])
    def test_non_schist_entry_non_list_args_returns_warn_not_crash(
        self, tmp_path, monkeypatch, bad_args
    ):
        """A dict cfg (passes the cfg guard) with a null/scalar args must not
        crash the `for a in args` scan — the gap the null-cfg test missed."""
        (tmp_path / ".claude.json").write_text(
            json.dumps({"mcpServers": {"other": {"args": bad_args}}})
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_mcp_config(None)
        assert r.status == "WARN"
        assert "no schist entry found" in r.message

    @pytest.mark.parametrize("bad_env", ["oops", [1, 2], 42])
    def test_schist_entry_non_dict_env_returns_result_not_crash(
        self, tmp_path, monkeypatch, bad_env
    ):
        """A truthy non-dict `env` survives the old `or {}` and would crash
        env.get when a vault_path is supplied (sub-check 2)."""
        fake_mcp = tmp_path / "fake-mcp" / "dist" / "index.js"
        fake_mcp.parent.mkdir(parents=True)
        fake_mcp.write_text("// stub\n")
        (tmp_path / ".claude.json").write_text(json.dumps({
            "mcpServers": {"schist": {"args": [str(fake_mcp)], "env": bad_env}}
        }))
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        with patch("schist.doctor._auto_detect_mcp_path", return_value=None):
            r = check_mcp_config(str(tmp_path / "vault"))
        # A non-dict env is treated as absent → no SCHIST_VAULT_PATH mismatch
        # warning, so the check passes on the otherwise-valid entry.
        assert r.status == "PASS"

    @pytest.mark.parametrize(
        "raw",
        [
            '{"mcpServers": {"schist": {"args": 42}}}',
            '{"mcpServers": {"schist": {"args": null}}}',
            '{"mcpServers": {"other": {"args": null}}}',
            '{"mcpServers": {"other": {"args": 42}}}',
        ],
    )
    def test_mcp_dist_dir_from_config_survives_bad_args(
        self, tmp_path, monkeypatch, raw
    ):
        (tmp_path / ".claude.json").write_text(raw)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        assert _mcp_dist_dir_from_config(None) is None

    def test_args0_missing_returns_warn(self, tmp_path, monkeypatch):
        """Issue #43 sub-check 1: WARN when args[0] doesn't exist on disk."""
        (tmp_path / ".claude.json").write_text(json.dumps({
            "mcpServers": {"schist": {
                "command": "node",
                "args": [str(tmp_path / "nope" / "missing.js")],
            }}
        }))
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_mcp_config(None)
        assert r.status == "WARN"
        assert "does not exist" in r.message

    def test_vault_path_env_mismatch_returns_warn(self, tmp_path, monkeypatch):
        """Issue #43 sub-check 2: WARN when entry's SCHIST_VAULT_PATH env
        differs from the current vault_path passed to the doctor."""
        fake_mcp = tmp_path / "fake-mcp" / "dist" / "index.js"
        fake_mcp.parent.mkdir(parents=True)
        fake_mcp.write_text("// stub\n")
        current_vault = tmp_path / "current-vault"
        current_vault.mkdir()
        wrong_vault = tmp_path / "old-vault"
        wrong_vault.mkdir()
        (tmp_path / ".claude.json").write_text(json.dumps({
            "mcpServers": {"schist": {
                "command": "node",
                "args": [str(fake_mcp)],
                "env": {"SCHIST_VAULT_PATH": str(wrong_vault)},
            }}
        }))
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_mcp_config(str(current_vault))
        assert r.status == "WARN"
        assert "SCHIST_VAULT_PATH" in r.message

    def test_aggregates_multiple_warnings(self, tmp_path, monkeypatch):
        """Multiple sub-check failures aggregate into ONE WARN result whose
        message lists each failure (joined with '; ')."""
        # Both args[0] missing AND env mismatch in the same entry.
        current_vault = tmp_path / "current"
        current_vault.mkdir()
        (tmp_path / ".claude.json").write_text(json.dumps({
            "mcpServers": {"schist": {
                "command": "node",
                "args": [str(tmp_path / "nope.js")],
                "env": {"SCHIST_VAULT_PATH": str(tmp_path / "old")},
            }}
        }))
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_mcp_config(str(current_vault))
        assert r.status == "WARN"
        assert "does not exist" in r.message
        assert "SCHIST_VAULT_PATH" in r.message
        assert "; " in r.message  # aggregated, not just one reason

    def test_auto_detect_drift_returns_warn(self, tmp_path, monkeypatch):
        """Issue #43 sub-check 3: WARN when the entry's args[0] differs from
        the auto-detected current mcp-server/dist/index.js."""
        # Set up a real-on-disk args[0] (so sub-check 1 passes)
        entry_mcp = tmp_path / "old-checkout" / "dist" / "index.js"
        entry_mcp.parent.mkdir(parents=True)
        entry_mcp.write_text("// stale\n")

        # Patch the auto-detect helper to return a different path.
        # The enhanced check_mcp_config calls a private helper for this; the
        # test patches that helper to return a synthetic 'current' path.
        # If implementation uses an inline auto-detect, the patch target is
        # `schist.doctor._auto_detect_mcp_path` (extract one in Task 5).
        with patch("schist.doctor._auto_detect_mcp_path",
                   return_value=str(tmp_path / "fresh-checkout" / "dist" / "index.js")):
            (tmp_path / ".claude.json").write_text(json.dumps({
                "mcpServers": {"schist": {
                    "command": "node",
                    "args": [str(entry_mcp)],
                }}
            }))
            monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
            r = check_mcp_config(None)
            assert r.status == "WARN"
            assert "auto-detected" in r.message or "differs" in r.message


class TestCheckMcpSchemaAlignment:
    """Guard against the OLD-MCP / NEW-ingest skew that surfaces as the
    misleading 'schist-ingest is older' error from ensureSchemaCurrent
    (mcp-server/src/sqlite-reader.ts:140-146).
    """

    def _write_dist_with_columns(self, dist_dir: Path, cols: list[str],
                                 concepts_cols: list[str] | None = None) -> None:
        """Stub a `sqlite-reader.js` containing a REQUIRED_DOCS_COLUMNS
        Set literal matching the regex in doctor.py, plus a
        REQUIRED_CONCEPTS_COLUMNS one when `concepts_cols` is given."""
        dist_dir.mkdir(parents=True, exist_ok=True)
        (dist_dir / "index.js").write_text("// stub\n")
        col_strs = ", ".join(f'"{c}"' for c in cols)
        text = f"const REQUIRED_DOCS_COLUMNS = new Set([\n  {col_strs},\n]);\n"
        if concepts_cols is not None:
            cc = ", ".join(f'"{c}"' for c in concepts_cols)
            text += f"export const REQUIRED_CONCEPTS_COLUMNS = new Set([\n  {cc},\n]);\n"
        (dist_dir / "sqlite-reader.js").write_text(text)

    def _run(self, tmp_path, monkeypatch, docs_cols, concepts_cols):
        dist_dir = tmp_path / "mcp" / "dist"
        self._write_dist_with_columns(dist_dir, docs_cols, concepts_cols)
        self._write_claude_json(tmp_path, dist_dir)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        return check_mcp_schema_alignment(None)

    def test_warn_when_mcp_expects_a_concepts_column_the_schema_lacks(self, tmp_path, monkeypatch):
        """#494: the same skew on the `concepts` table, which the docs-only
        check passed."""
        from schist.doctor import _canonical_concepts_columns, _canonical_docs_columns
        concepts = _canonical_concepts_columns()
        assert concepts is not None and {"slug", "title"} <= concepts
        r = self._run(tmp_path, monkeypatch, sorted(_canonical_docs_columns()),
                      sorted(concepts | {"summary"}))
        assert r.status == "WARN", r.message
        assert "concepts.summary" in r.message
        assert r.fix is not None and "npm run build" in r.fix

    def test_pass_when_concepts_columns_are_in_the_schema(self, tmp_path, monkeypatch):
        from schist.doctor import _canonical_docs_columns
        r = self._run(tmp_path, monkeypatch, sorted(_canonical_docs_columns()),
                      ["slug", "title", "description", "tags"])
        assert r.status == "PASS", r.message
        assert "4 required concepts columns" in r.message

    def test_a_dist_without_the_concepts_constant_is_checked_on_docs_alone(self, tmp_path, monkeypatch):
        from schist.doctor import _canonical_docs_columns
        r = self._run(tmp_path, monkeypatch, sorted(_canonical_docs_columns()), None)
        assert r.status == "PASS", r.message
        assert "concepts" not in r.message

    def _write_claude_json(self, tmp_path: Path, dist_dir: Path) -> None:
        (tmp_path / ".claude.json").write_text(json.dumps({
            "mcpServers": {"schist": {
                "command": "node", "args": [str(dist_dir / "index.js")],
            }}
        }))

    def test_pass_when_sets_match(self, tmp_path, monkeypatch):
        """In-sync MCP dist + schema.sql → PASS."""
        # Canonical columns are derived from the bundled schema.sql; use
        # _canonical_docs_columns to pin the test to whatever schist ships.
        from schist.doctor import _canonical_docs_columns
        canonical = _canonical_docs_columns()
        assert canonical is not None, "test prerequisite: schema.sql must load"
        dist_dir = tmp_path / "mcp" / "dist"
        self._write_dist_with_columns(dist_dir, sorted(canonical))
        self._write_claude_json(tmp_path, dist_dir)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_mcp_schema_alignment(None)
        assert r.status == "PASS", r.message
        assert "in sync" in r.message

    def test_warn_when_mcp_expects_retired_column(self, tmp_path, monkeypatch):
        """The #146 scenario: MCP dist still lists `domain` after the
        ingest schema dropped it. doctor must WARN with a 'rebuild MCP'
        fix — NOT 'reinstall schist-ingest' (the misleading runtime error)."""
        from schist.doctor import _canonical_docs_columns
        canonical = _canonical_docs_columns()
        assert canonical is not None
        stale_cols = sorted(canonical | {"domain"})
        dist_dir = tmp_path / "mcp" / "dist"
        self._write_dist_with_columns(dist_dir, stale_cols)
        self._write_claude_json(tmp_path, dist_dir)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_mcp_schema_alignment(None)
        assert r.status == "WARN"
        assert "retired columns: domain" in r.message
        assert r.fix is not None and "npm run build" in r.fix

    def test_pass_when_mcp_required_is_proper_subset(self, tmp_path, monkeypatch):
        """Canonical-only columns (e.g. `created_at`, `updated_at`) that MCP
        doesn't read aren't a skew. The check must NOT warn on the reverse
        direction — MCP only declares the columns it SELECTs, by design."""
        from schist.doctor import _canonical_docs_columns
        canonical = _canonical_docs_columns()
        assert canonical is not None
        # Drop a column MCP doesn't need to read — pick a timestamp that
        # really is in the canonical set but absent from REQUIRED_DOCS_COLUMNS.
        assert {"created_at", "updated_at"} <= canonical, (
            "test prerequisite: timestamp columns must be in canonical schema"
        )
        cols_mcp_reads = sorted(canonical - {"created_at", "updated_at"})
        dist_dir = tmp_path / "mcp" / "dist"
        self._write_dist_with_columns(dist_dir, cols_mcp_reads)
        self._write_claude_json(tmp_path, dist_dir)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_mcp_schema_alignment(None)
        assert r.status == "PASS", r.message
        assert "in sync" in r.message

    def test_skip_when_no_mcp_config(self, tmp_path, monkeypatch):
        """No MCP entry configured → SKIP, not FAIL (check_mcp_config
        already surfaces the missing-entry case)."""
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_mcp_schema_alignment(None)
        assert r.status == "SKIP"
        assert "no MCP config" in r.message

    def test_skip_when_dist_predates_drift_detection(self, tmp_path, monkeypatch):
        """Pre-#145 MCP dist doesn't declare REQUIRED_DOCS_COLUMNS — SKIP
        instead of misreporting the unparseable file as a skew."""
        dist_dir = tmp_path / "mcp" / "dist"
        dist_dir.mkdir(parents=True)
        (dist_dir / "index.js").write_text("// stub\n")
        (dist_dir / "sqlite-reader.js").write_text(
            "// older MCP server — no REQUIRED_DOCS_COLUMNS yet\n"
        )
        self._write_claude_json(tmp_path, dist_dir)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_mcp_schema_alignment(None)
        assert r.status == "SKIP"
        assert "REQUIRED_DOCS_COLUMNS not declared" in r.message


class TestCheckIndexSchemaVersion:
    """#130 D3: the column-based alignment check above cannot see a pure
    schemaVersion bump (no new column the MCP reader SELECTs). This check
    compares the vault index's user_version, the installed CLI's
    INDEX_SCHEMA_VERSION, and the MCP dist's baked schemaVersion, and must
    name the direction-correct remedy — the runtime error from
    ensureSchemaCurrent claims doctor diagnoses the direction, so it has to."""

    def _write_dist_with_version(self, dist_dir: Path, version: int) -> None:
        dist_dir.mkdir(parents=True, exist_ok=True)
        (dist_dir / "index.js").write_text("// stub\n")
        (dist_dir / "sqlite-reader.js").write_text(
            "export const INDEX_CONTRACT_FALLBACK = {\n"
            f"    schemaVersion: {version},\n"
            '    tables: ["docs"],\n'
            "};\n"
        )

    def _write_claude_json(self, tmp_path: Path, dist_dir: Path) -> None:
        (tmp_path / ".claude.json").write_text(json.dumps({
            "mcpServers": {"schist": {
                "command": "node", "args": [str(dist_dir / "index.js")],
            }}
        }))

    def _make_vault(self, tmp_path: Path, stamped: int) -> str:
        vault = tmp_path / "vault"
        (vault / ".schist").mkdir(parents=True)
        conn = sqlite3.connect(vault / ".schist" / "schist.db")
        conn.execute("CREATE TABLE docs (id TEXT PRIMARY KEY)")
        conn.execute(f"PRAGMA user_version = {stamped}")
        conn.commit()
        conn.close()
        return str(vault)

    def test_pass_when_all_current(self, tmp_path, monkeypatch):
        from schist.doctor import INDEX_SCHEMA_VERSION, check_index_schema_version

        vault = self._make_vault(tmp_path, INDEX_SCHEMA_VERSION)
        dist_dir = tmp_path / "mcp" / "dist"
        self._write_dist_with_version(dist_dir, INDEX_SCHEMA_VERSION)
        self._write_claude_json(tmp_path, dist_dir)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_index_schema_version(vault)
        assert r.status == "PASS", r.message
        assert f"index v{INDEX_SCHEMA_VERSION}" in r.message
        assert f"MCP dist v{INDEX_SCHEMA_VERSION}" in r.message

    def test_pass_when_index_unstamped(self, tmp_path, monkeypatch):
        """user_version=0 is the in-flight/pre-marker state, not a skew."""
        from schist.doctor import check_index_schema_version

        vault = self._make_vault(tmp_path, 0)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_index_schema_version(vault)
        assert r.status == "PASS", r.message
        assert "unstamped" in r.message

    def test_warn_when_index_newer_than_cli(self, tmp_path, monkeypatch):
        """Index stamped by something newer → remedy is upgrading the CLI,
        NOT re-running ingest (which would silently downgrade the index)."""
        from schist.doctor import INDEX_SCHEMA_VERSION, check_index_schema_version

        vault = self._make_vault(tmp_path, INDEX_SCHEMA_VERSION + 1)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_index_schema_version(vault)
        assert r.status == "WARN"
        assert "NEWER" in r.message
        assert r.fix is not None and "uv tool install" in r.fix

    def test_warn_when_index_older_than_cli(self, tmp_path, monkeypatch):
        """Index predates the installed CLI's schema → remedy is a rebuild.
        (Requires INDEX_SCHEMA_VERSION >= 2 to be reachable, so pin the
        module constant doctor uses.)"""
        from schist.doctor import check_index_schema_version

        monkeypatch.setattr("schist.doctor.INDEX_SCHEMA_VERSION", 2)
        vault = self._make_vault(tmp_path, 1)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_index_schema_version(vault)
        assert r.status == "WARN"
        assert "stamped v1" in r.message
        assert r.fix is not None and "schist-ingest --vault" in r.fix

    def test_warn_when_mcp_dist_newer_than_cli(self, tmp_path, monkeypatch):
        """The runtime-error direction: newer mcp-server + older installed
        schist-ingest. Remedy is upgrading the CLI."""
        from schist.doctor import INDEX_SCHEMA_VERSION, check_index_schema_version

        vault = self._make_vault(tmp_path, INDEX_SCHEMA_VERSION)
        dist_dir = tmp_path / "mcp" / "dist"
        self._write_dist_with_version(dist_dir, INDEX_SCHEMA_VERSION + 1)
        self._write_claude_json(tmp_path, dist_dir)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_index_schema_version(vault)
        assert r.status == "WARN"
        assert "MCP dist expects" in r.message
        assert r.fix is not None and "uv tool install" in r.fix

    def test_warn_when_mcp_dist_older_than_cli(self, tmp_path, monkeypatch):
        """Reverse skew: stale MCP dist. Remedy is rebuilding the dist —
        the direction the runtime error cannot tell the user about."""
        from schist.doctor import check_index_schema_version

        monkeypatch.setattr("schist.doctor.INDEX_SCHEMA_VERSION", 2)
        vault = self._make_vault(tmp_path, 2)
        dist_dir = tmp_path / "mcp" / "dist"
        self._write_dist_with_version(dist_dir, 1)
        self._write_claude_json(tmp_path, dist_dir)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_index_schema_version(vault)
        assert r.status == "WARN"
        assert r.fix is not None and "npm run build" in r.fix

    def test_skip_without_index_db(self, tmp_path, monkeypatch):
        from schist.doctor import check_index_schema_version

        vault = tmp_path / "vault"
        vault.mkdir()
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_index_schema_version(str(vault))
        assert r.status == "SKIP"

    def test_skip_when_dist_predates_the_contract(self, tmp_path, monkeypatch):
        """Pre-slice-B dist has no INDEX_CONTRACT_FALLBACK — the dist leg is
        silently skipped, not misreported as skew."""
        from schist.doctor import INDEX_SCHEMA_VERSION, check_index_schema_version

        vault = self._make_vault(tmp_path, INDEX_SCHEMA_VERSION)
        dist_dir = tmp_path / "mcp" / "dist"
        dist_dir.mkdir(parents=True)
        (dist_dir / "index.js").write_text("// stub\n")
        (dist_dir / "sqlite-reader.js").write_text("// older MCP server\n")
        self._write_claude_json(tmp_path, dist_dir)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_index_schema_version(vault)
        assert r.status == "PASS", r.message
        assert "MCP dist" not in r.message


class TestCheckSkillToolReferences:
    """Guard against skills calling MCP tools the server no longer exposes —
    the request_capabilities (#72/#76) removal left dangling
    `mcp__schist__request_capabilities` calls in shared skills."""

    def _write_registry(self, dist_dir: Path, live: list[str], removed: list[str]) -> None:
        dist_dir.mkdir(parents=True, exist_ok=True)
        (dist_dir / "index.js").write_text("// stub\n")
        tool_defs = "\n".join(
            f'  {{ name: "{t}", description: "x" }},' for t in live
        )
        removed_keys = "\n".join(f'  {t}: "gone",' for t in removed)
        (dist_dir / "tool-registry.js").write_text(
            f"export const tools = [\n{tool_defs}\n];\n"
            f"export const REMOVED_TOOLS = {{\n{removed_keys}\n}};\n"
        )

    def _write_claude_json(self, home: Path, dist_dir: Path) -> None:
        (home / ".claude.json").write_text(json.dumps({
            "mcpServers": {"schist": {
                "command": "node", "args": [str(dist_dir / "index.js")],
            }}
        }))

    def _write_skill(self, skills_dir: Path, name: str, tools: list[str]) -> None:
        d = skills_dir / name
        d.mkdir(parents=True, exist_ok=True)
        refs = "\n".join(f"  - mcp__schist__{t}" for t in tools)
        (d / "SKILL.md").write_text(f"---\nallowed-tools:\n{refs}\n---\n# {name}\n")

    def test_pass_when_all_refs_resolve(self, tmp_path, monkeypatch):
        vault = tmp_path / "vault"
        skills = vault / "shared" / "skills"
        self._write_skill(skills, "learn", ["add_memory", "search_memory"])
        dist_dir = tmp_path / "mcp" / "dist"
        self._write_registry(dist_dir, ["add_memory", "search_memory"], [])
        self._write_claude_json(tmp_path, dist_dir)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_skill_tool_references(str(vault))
        assert r.status == "PASS", r.message

    def test_warn_on_removed_tool(self, tmp_path, monkeypatch):
        vault = tmp_path / "vault"
        skills = vault / "shared" / "skills"
        self._write_skill(skills, "learn", ["add_memory", "request_capabilities"])
        dist_dir = tmp_path / "mcp" / "dist"
        self._write_registry(dist_dir, ["add_memory"], ["request_capabilities"])
        self._write_claude_json(tmp_path, dist_dir)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_skill_tool_references(str(vault))
        assert r.status == "WARN"
        assert "request_capabilities (removed" in r.message
        # The relative path names the offending skill, not a bare basename —
        # every skill's file is SKILL.md, so "learn/SKILL.md" must survive.
        assert "learn/SKILL.md" in r.message
        assert r.fix is not None and "restart" in r.fix.lower()

    def test_lists_each_skill_separately(self, tmp_path, monkeypatch):
        # Two skills reference the same removed tool. The bare basename would
        # collapse both to "SKILL.md"; the relative path keeps them distinct so
        # the user knows every file to fix.
        vault = tmp_path / "vault"
        skills = vault / "shared" / "skills"
        self._write_skill(skills, "learn", ["request_capabilities"])
        self._write_skill(skills, "handoff", ["request_capabilities"])
        dist_dir = tmp_path / "mcp" / "dist"
        self._write_registry(dist_dir, ["add_memory"], ["request_capabilities"])
        self._write_claude_json(tmp_path, dist_dir)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_skill_tool_references(str(vault))
        assert r.status == "WARN"
        assert "learn/SKILL.md" in r.message
        assert "handoff/SKILL.md" in r.message

    def test_removed_parser_ignores_prose_colons(self, tmp_path):
        # A tombstone message containing "word:" (e.g. "unlock step: write")
        # must not be misread as a removed-tool key — only line-leading object
        # keys count.
        from schist.doctor import _extract_mcp_removed_tools
        dist_dir = tmp_path / "mcp" / "dist"
        dist_dir.mkdir(parents=True)
        (dist_dir / "tool-registry.js").write_text(
            "export const REMOVED_TOOLS = {\n"
            '    request_capabilities: "removed. there is no unlock step: write "\n'
            '        + "tools are callable directly. note: just call them.",\n'
            "};\n"
        )
        assert _extract_mcp_removed_tools(dist_dir) == {"request_capabilities"}

    def test_removed_parser_handles_brace_in_message(self, tmp_path):
        # A tombstone message containing a literal `}` must not truncate the
        # block early and drop later keys.
        from schist.doctor import _extract_mcp_removed_tools
        dist_dir = tmp_path / "mcp" / "dist"
        dist_dir.mkdir(parents=True)
        (dist_dir / "tool-registry.js").write_text(
            "export const REMOVED_TOOLS = {\n"
            '    old_one: "use the object } literal form instead",\n'
            '    old_two: "also gone",\n'
            "};\n"
        )
        assert _extract_mcp_removed_tools(dist_dir) == {"old_one", "old_two"}

    def test_tool_name_parser_ignores_name_in_description(self, tmp_path):
        # A `name: "x"` inside a description string or comment must not be
        # harvested as a live tool — that would mask a stale skill reference.
        from schist.doctor import _extract_mcp_tool_names
        dist_dir = tmp_path / "mcp" / "dist"
        dist_dir.mkdir(parents=True)
        (dist_dir / "tool-registry.js").write_text(
            '// name: "comment_ghost" should be ignored\n'
            "export const tools = [\n"
            '  { name: "real_tool", description: "mentions name: \\"prose_ghost\\" inline" },\n'
            "];\n"
        )
        names = _extract_mcp_tool_names(dist_dir)
        assert names == {"real_tool"}

    def test_scans_symlinked_skill_dir(self, tmp_path, monkeypatch):
        # Shared skills are commonly symlinked into the vault. The scan must
        # descend into symlinked directories or it misses exactly those skills.
        vault = tmp_path / "vault"
        skills = vault / "shared" / "skills"
        skills.mkdir(parents=True)
        real_skill = tmp_path / "real-skills" / "learn"
        real_skill.mkdir(parents=True)
        (real_skill / "SKILL.md").write_text(
            "---\nallowed-tools:\n  - mcp__schist__request_capabilities\n---\n"
        )
        (skills / "learn").symlink_to(real_skill, target_is_directory=True)
        dist_dir = tmp_path / "mcp" / "dist"
        self._write_registry(dist_dir, ["add_memory"], ["request_capabilities"])
        self._write_claude_json(tmp_path, dist_dir)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_skill_tool_references(str(vault))
        assert r.status == "WARN"
        assert "request_capabilities (removed" in r.message
        assert "learn/SKILL.md" in r.message

    def test_warn_on_unknown_tool(self, tmp_path, monkeypatch):
        vault = tmp_path / "vault"
        skills = vault / "shared" / "skills"
        self._write_skill(skills, "weird", ["frobnicate"])
        dist_dir = tmp_path / "mcp" / "dist"
        self._write_registry(dist_dir, ["add_memory"], [])
        self._write_claude_json(tmp_path, dist_dir)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_skill_tool_references(str(vault))
        assert r.status == "WARN"
        assert "frobnicate (unknown" in r.message

    def test_skip_when_no_skills_dir(self, tmp_path, monkeypatch):
        vault = tmp_path / "vault"
        vault.mkdir()
        dist_dir = tmp_path / "mcp" / "dist"
        self._write_registry(dist_dir, ["add_memory"], [])
        self._write_claude_json(tmp_path, dist_dir)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_skill_tool_references(str(vault))
        assert r.status == "SKIP"
        assert "shared/skills" in r.message

    def test_skip_when_no_mcp_config(self, tmp_path, monkeypatch):
        vault = tmp_path / "vault"
        self._write_skill(vault / "shared" / "skills", "learn", ["add_memory"])
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_skill_tool_references(str(vault))
        assert r.status == "SKIP"
        assert "no MCP config" in r.message


# ---------------------------------------------------------------------------
# Integration: run_doctor
# ---------------------------------------------------------------------------


class TestRunDoctor:
    def test_no_vault_text(self, capsys):
        results = run_doctor(None, None, as_json=False)
        assert any(r.status == "SKIP" for r in results)
        captured = capsys.readouterr()
        assert "[PASS] Python:" in captured.out

    def test_no_vault_json(self, capsys):
        results = run_doctor(None, None, as_json=True)
        captured = capsys.readouterr()
        data = json.loads(captured.out)
        assert isinstance(data, list)
        assert any(d["label"] == "Python" for d in data)

    def test_full_vault(self, tmp_path, capsys):
        # Set up a minimal valid vault
        _real_repo(tmp_path)
        (tmp_path / ".git" / "hooks").mkdir(exist_ok=True)
        # Both hooks: #536 added a pre-commit check, and this "minimal valid
        # vault" stopped being valid without one. It installed post-commit
        # only, and its asserted-label set below omitted "Pre-commit hook", so
        # the new check FAILed here and nothing noticed (#555).
        for _name in ("post-commit", "pre-commit"):
            _hook = tmp_path / ".git" / "hooks" / _name
            _hook.write_text("#!/bin/sh\n")
            _hook.chmod(0o755)  # #460: sync.py installs hooks 0o755; git skips
                                # a non-executable one, so doctor FAILs on it.
        (tmp_path / "schist.yaml").write_text(yaml.dump({"name": "test"}))

        db = tmp_path / ".schist" / "schist.db"
        db.parent.mkdir(parents=True)
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE docs (id TEXT)")
        conn.execute("CREATE TABLE concepts (id TEXT)")
        conn.execute("CREATE TABLE edges (source TEXT, target TEXT)")
        conn.commit()
        conn.close()

        with patch("shutil.which", return_value="/usr/bin/schist-ingest"):
            results = run_doctor(str(tmp_path), str(db), as_json=False)

        captured = capsys.readouterr()
        assert "[PASS] Python:" in captured.out
        assert "[PASS] Vault:" in captured.out
        assert "[PASS] schist.yaml:" in captured.out
        assert "[PASS] SQLite:" in captured.out
        # Vault-specific checks should all pass
        vault_labels = {"Vault", "Git repo", "schist.yaml", "SQLite",
                        "Post-commit hook", "Pre-commit hook", "Hooks path",
                        "Ingest"}
        vault_results = [r for r in results if r.label in vault_labels]
        assert all(r.status == "PASS" for r in vault_results)
        # Registration, not just behaviour: an intersection assertion passes
        # vacuously for a check that was never run.
        assert vault_labels <= {r.label for r in results}


# ---------------------------------------------------------------------------
# check_spoke_acl_drift tests
# ---------------------------------------------------------------------------

from schist.doctor import check_spoke_acl_drift  # noqa: E402


def _write_vault(tmp_path: Path, schist_yaml: str, vault_yaml: str | None,
                 spoke_yaml: str | None) -> Path:
    (tmp_path / "schist.yaml").write_text(schist_yaml)
    if vault_yaml is not None:
        (tmp_path / "vault.yaml").write_text(vault_yaml)
    if spoke_yaml is not None:
        (tmp_path / ".schist").mkdir(exist_ok=True)
        (tmp_path / ".schist" / "spoke.yaml").write_text(spoke_yaml)
    return tmp_path


def test_drift_present_warns(tmp_path: Path) -> None:
    _write_vault(
        tmp_path,
        schist_yaml="directories:\n  notes: notes/\n  papers: papers/\n  logs: logs/\n",
        vault_yaml="""\
vault_version: 1
name: test
scope_convention: flat
participants:
  - name: orcd
    type: spoke
    default_scope: global
access:
  orcd:
    read: ["*"]
    write: [notes, papers]
""",
        spoke_yaml="hub: file:///fake\nidentity: orcd\nscope: global\n",
    )
    result = check_spoke_acl_drift(str(tmp_path))
    assert result.status == "WARN"
    assert "logs" in result.message
    assert "orcd" in result.message


def test_no_drift_passes(tmp_path: Path) -> None:
    _write_vault(
        tmp_path,
        schist_yaml="directories:\n  notes: notes/\n",
        vault_yaml="""\
vault_version: 1
name: test
scope_convention: flat
participants:
  - name: orcd
    type: spoke
    default_scope: global
access:
  orcd:
    read: ["*"]
    write: [notes]
""",
        spoke_yaml="hub: file:///fake\nidentity: orcd\nscope: global\n",
    )
    result = check_spoke_acl_drift(str(tmp_path))
    assert result.status == "PASS"


def test_no_vault_yaml_skips(tmp_path: Path) -> None:
    _write_vault(
        tmp_path,
        schist_yaml="directories:\n  notes: notes/\n",
        vault_yaml=None,
        spoke_yaml="hub: file:///fake\nidentity: orcd\nscope: global\n",
    )
    result = check_spoke_acl_drift(str(tmp_path))
    assert result.status == "SKIP"


def test_not_a_spoke_skips(tmp_path: Path) -> None:
    _write_vault(
        tmp_path,
        schist_yaml="directories:\n  notes: notes/\n",
        vault_yaml="""\
vault_version: 1
name: standalone
scope_convention: flat
participants:
  - name: local
    type: agent
    default_scope: global
access:
  local:
    read: ["*"]
    write: ["*"]
""",
        spoke_yaml=None,  # not a spoke
    )
    result = check_spoke_acl_drift(str(tmp_path))
    assert result.status == "SKIP"


def test_wildcard_grant_passes(tmp_path: Path) -> None:
    _write_vault(
        tmp_path,
        schist_yaml="directories:\n  notes: notes/\n  logs: logs/\n",
        vault_yaml="""\
vault_version: 1
name: test
scope_convention: flat
participants:
  - name: admin
    type: spoke
    default_scope: global
access:
  admin:
    read: ["*"]
    write: ["*"]
""",
        spoke_yaml="hub: file:///fake\nidentity: admin\nscope: global\n",
    )
    result = check_spoke_acl_drift(str(tmp_path))
    assert result.status == "PASS"


# ---------------------------------------------------------------------------
# Default directory layout: the configuration the check was blind to (#614)
# ---------------------------------------------------------------------------

_SEED_GRANT = ["research", "concepts", "decisions", "notes", "ops", "papers"]


def _write_default_layout_vault(tmp_path: Path, write_grant: list[str]) -> Path:
    """A spoke with NO schist.yaml — the common case, and the blind one.

    The grant defaults to exactly what `_build_seed_vault` gives a
    participant, so a PASS here means the stock install is clean rather than
    that the check gave up.
    """
    (tmp_path / "vault.yaml").write_text(
        "vault_version: 1\n"
        "name: test\n"
        "scope_convention: flat\n"
        "participants:\n"
        "  - name: orcd\n"
        "    type: spoke\n"
        "    default_scope: global\n"
        "access:\n"
        "  orcd:\n"
        '    read: ["*"]\n'
        f"    write: [{', '.join(write_grant)}]\n"
    )
    (tmp_path / ".schist").mkdir(exist_ok=True)
    (tmp_path / ".schist" / "spoke.yaml").write_text(
        "hub: file:///fake\nidentity: orcd\nscope: global\n")
    assert not (tmp_path / "schist.yaml").exists()
    return tmp_path


def test_default_layout_vault_is_checked_not_skipped(tmp_path: Path) -> None:
    """The defect itself. Reading schist.yaml directly and SKIPping on
    FileNotFoundError meant ACL drift was never detected for any vault on the
    default layout — a no-op diagnostic in exactly the configuration where
    drift is least likely to be noticed."""
    vault = _write_default_layout_vault(tmp_path, _SEED_GRANT)
    result = check_spoke_acl_drift(str(vault))
    assert result.status == "PASS", result.message
    assert "schist.yaml" not in result.message


def test_default_layout_vault_detects_real_drift(tmp_path: Path) -> None:
    """The capability the SKIP was hiding: a stock spoke whose grant really is
    short must now be reported."""
    vault = _write_default_layout_vault(
        tmp_path, [d for d in _SEED_GRANT if d != "ops"])
    result = check_spoke_acl_drift(str(vault))
    assert result.status == "WARN"
    assert "ops" in result.message
    assert "orcd" in result.message


def test_default_layout_does_not_flag_infra_dirs(tmp_path: Path) -> None:
    """The half the issue's suggested fix omits, and the reason it cannot be
    applied as written.

    The default directory list carries `projects/` and `logs/`, which
    `_build_seed_vault` deliberately does not grant. Resolving directories
    through the shared helper without dropping them makes a DEFAULT hub plus a
    DEFAULT spoke report drift, telling the user to request grants that are
    withheld on purpose — a silent SKIP traded for a confident wrong answer on
    every stock install.
    """
    vault = _write_default_layout_vault(tmp_path, _SEED_GRANT)
    result = check_spoke_acl_drift(str(vault))
    assert result.status == "PASS", result.message
    assert "projects" not in result.message
    assert "logs" not in result.message


def test_explicit_dict_directories_are_not_replaced_by_the_default(
        tmp_path: Path) -> None:
    """An authored `directories:` must survive the new fallback.

    `commands._directories` honours `directories` only when it is a LIST and
    silently substitutes the packaged default for a DICT — which is the
    canonical shape this check documents. So routing the authored branch
    through it discards the user's config and reports the default's
    directories instead: this vault declares only `notes` and grants only
    `notes`, and would WARN about papers/research/decisions/ops it never
    asked for.
    """
    _write_vault(
        tmp_path,
        schist_yaml="directories:\n  notes: notes/\n",
        vault_yaml="""\
vault_version: 1
name: test
scope_convention: flat
participants:
  - name: orcd
    type: spoke
    default_scope: global
access:
  orcd:
    read: ["*"]
    write: [notes]
""",
        spoke_yaml="hub: file:///fake\nidentity: orcd\nscope: global\n",
    )
    result = check_spoke_acl_drift(str(tmp_path))
    assert result.status == "PASS", result.message
    for inherited in ("papers", "research", "decisions", "ops"):
        assert inherited not in result.message


def test_non_dict_schist_yaml_top_level_does_not_crash(tmp_path: Path) -> None:
    """#630: a hand-edited schist.yaml whose top level is a list, not a dict,
    must not raise AttributeError out of `.get("directories")`. It degrades
    to "no directories declared" and falls through to the same default-layout
    resolution as a vault with no schist.yaml at all — not a SKIP, since the
    fallback resolver can still answer the question."""
    vault = _write_default_layout_vault(tmp_path, _SEED_GRANT)
    (vault / "schist.yaml").write_text("- notes/\n- papers/\n")
    result = check_spoke_acl_drift(str(vault))
    assert result.status == "PASS", result.message


def test_malformed_yaml_skips_without_stderr(tmp_path: Path, capsys) -> None:
    """#632: syntactically invalid YAML must SKIP the check, not take down
    the whole `doctor` run with the SystemExit that
    `commands._resolve_schema_config` raises on a read error."""
    vault = _write_default_layout_vault(tmp_path, _SEED_GRANT)
    (vault / "schist.yaml").write_text("key: [unclosed\n")
    result = check_spoke_acl_drift(str(vault))
    assert result.status == "SKIP", result.message
    assert capsys.readouterr().err == ""


def test_non_utf8_schist_yaml_skips_without_stderr(tmp_path: Path, capsys) -> None:
    """#654: an authored file that cannot be decoded must not crash doctor."""
    vault = _write_default_layout_vault(tmp_path, _SEED_GRANT)
    (vault / "schist.yaml").write_bytes(b"directories: \xff\n")
    result = check_spoke_acl_drift(str(vault))
    assert result.status == "SKIP", result.message
    assert "UTF-8" in result.message
    assert capsys.readouterr().err == ""


class TestHubAclDrift:
    def _make_hub(self, tmp_path):
        import shutil
        if shutil.which("git") is None:
            import pytest as _pytest
            _pytest.skip("git not available")
        from types import SimpleNamespace
        from schist.sync import init_hub
        hub = tmp_path / "hub.git"
        init_hub(SimpleNamespace(name="v", participant=["alpha", "beta"]), str(hub))
        return hub

    def test_skip_without_hub_path(self):
        from schist.doctor import check_hub_acl_drift
        r = check_hub_acl_drift(None)
        assert r.status == "SKIP"

    def test_warns_on_dir_granted_to_nobody(self, tmp_path):
        # 'decisions' is in default.yaml expected dirs and seeded to both;
        # revoke from BOTH -> signal (a) fires.
        from schist import hub_admin
        from schist.doctor import check_hub_acl_drift
        hub = self._make_hub(tmp_path)
        hub_admin.apply_mutation(hub, lambda d: hub_admin.revoke_write(d, "alpha", "decisions"), "m")
        hub_admin.apply_mutation(hub, lambda d: hub_admin.revoke_write(d, "beta", "decisions"), "m")
        r = check_hub_acl_drift(str(hub))
        assert r.status == "WARN"
        assert "decisions" in r.message

    def test_warns_on_cross_participant_inconsistency(self, tmp_path):
        # Grant 'logs' to alpha only -> signal (b). 'logs' is infra (excluded
        # from expected dirs) so signal (a) won't fire for it.
        from schist import hub_admin
        from schist.doctor import check_hub_acl_drift
        hub = self._make_hub(tmp_path)
        hub_admin.apply_mutation(hub, lambda d: hub_admin.grant_write(d, "alpha", "logs"), "m")
        r = check_hub_acl_drift(str(hub))
        assert r.status == "WARN"
        assert "logs" in r.message

    def test_wildcard_writer_not_reported_as_lacking(self, tmp_path):
        """#512: an admin identity with write:['*'] is never a 'holder'.

        Seen live on a real hub: pi holds ['*'] but signal (b) built
        `holders` from concrete strings only, so pi was reported as lacking
        every dir any other participant held — nine false-positive lines.
        """
        from schist import hub_admin
        from schist.doctor import check_hub_acl_drift
        hub = self._make_hub(tmp_path)

        # Direct dict mutation, not participant_add: hub_admin deliberately
        # refuses to create a '*' writer (it also authorizes editing
        # vault.yaml over SSH), so a hand-seeded admin identity like the
        # production hub's pi can only be reproduced this way.
        def make_alpha_wildcard(d):
            d["access"]["alpha"]["write"] = ["*"]
            return True

        hub_admin.apply_mutation(hub, make_alpha_wildcard, "m")
        # 'logs' is infra (excluded from signal (a)), held by beta only.
        hub_admin.apply_mutation(
            hub, lambda d: hub_admin.grant_write(d, "beta", "logs"), "m")
        r = check_hub_acl_drift(str(hub))
        assert r.status == "PASS", r.message

    def test_holder_list_counts_effective_coverage(self, tmp_path):
        """#512: a wildcard writer appears in 'held by' when the WARN fires.

        Signal (b) previously listed only literal grantees, so a genuine drift
        line understated who could write the dir — the admin identity was
        missing from the very sentence an operator acts on.
        """
        from schist import hub_admin
        from schist.doctor import check_hub_acl_drift
        hub = self._make_hub(tmp_path)

        def make_alpha_wildcard(d):
            d["access"]["alpha"]["write"] = ["*"]
            return True

        hub_admin.apply_mutation(hub, make_alpha_wildcard, "m")
        # 'logs' is infra, so only signal (b) can fire for it. beta holds it
        # literally, gamma not at all, alpha via the wildcard.
        hub_admin.apply_mutation(
            hub, lambda d: hub_admin.participant_add(d, "gamma", write=["notes"]),
            "m")
        hub_admin.apply_mutation(
            hub, lambda d: hub_admin.grant_write(d, "beta", "logs"), "m")
        r = check_hub_acl_drift(str(hub))
        assert r.status == "WARN"
        assert "'logs' held by alpha, beta but not gamma" in r.message

    def test_parent_grant_not_reported_as_lacking(self, tmp_path):
        """#512: a parent grant covers a child scope, per _scope_matches."""
        from schist import hub_admin
        from schist.doctor import check_hub_acl_drift
        hub = self._make_hub(tmp_path)
        hub_admin.apply_mutation(
            hub, lambda d: hub_admin.grant_write(d, "beta", "research"), "m")
        hub_admin.apply_mutation(
            hub, lambda d: hub_admin.grant_write(d, "alpha", "research/mario"), "m")
        r = check_hub_acl_drift(str(hub))
        # beta's 'research' covers alpha's concrete 'research/mario' child, so
        # the whole check is clean — asserting on status rather than on the
        # absence of a message substring, which would pass vacuously if the
        # message format ever changed.
        assert r.status == "PASS", r.message

    def test_pass_when_consistent_and_covered(self, tmp_path):
        from schist.doctor import check_hub_acl_drift
        hub = self._make_hub(tmp_path)
        r = check_hub_acl_drift(str(hub))
        # Seed grants all 6 content dirs to both; infra dirs (logs/projects)
        # excluded from expected -> no drift.
        assert r.status == "PASS"

    def test_skip_when_expected_dirs_unavailable(self, tmp_path, monkeypatch):
        import schist.doctor as doctor_mod
        from schist.doctor import check_hub_acl_drift
        hub = self._make_hub(tmp_path)

        def boom(_hub):
            raise FileNotFoundError("default.yaml missing")

        monkeypatch.setattr(doctor_mod, "_hub_expected_dirs", boom)
        r = check_hub_acl_drift(str(hub))
        assert r.status == "SKIP"


class TestCheckHubVaultYaml:
    """The doctor check reads vault.yaml with the hook's own function, so
    the states that make the hook refuse everything FAIL here first."""

    @pytest.fixture
    def hub(self, tmp_path):
        import shutil
        if shutil.which("git") is None:
            pytest.skip("git not available")
        from types import SimpleNamespace
        from schist.sync import init_hub
        hub = tmp_path / "hub.git"
        init_hub(SimpleNamespace(name="v", participant=["alpha"]), str(hub))
        return hub

    def _commit_vault_yaml(self, hub, data: bytes):
        import subprocess
        git = ["git", "--git-dir", str(hub)]
        blob = subprocess.run(git + ["hash-object", "-w", "--stdin"], input=data,
                              capture_output=True, check=True).stdout.strip().decode()
        index = hub / "doctor-test.index"
        env = {**os.environ, "GIT_INDEX_FILE": str(index)}
        subprocess.run(git + ["read-tree", "HEAD"], env=env, check=True)
        subprocess.run(git + ["update-index", "--cacheinfo", f"100644,{blob},vault.yaml"],
                       env=env, check=True)
        tree = subprocess.run(git + ["write-tree"], env=env, capture_output=True,
                              check=True).stdout.strip().decode()
        commit = subprocess.run(git + ["-c", "user.name=t", "-c", "user.email=t@example.com",
                                       "commit-tree", tree, "-p", "HEAD", "-m", "v"],
                                capture_output=True, check=True).stdout.strip().decode()
        subprocess.run(git + ["update-ref", "refs/heads/main", commit], check=True)
        index.unlink()

    def test_a_readable_vault_yaml_passes(self, hub):
        from schist.doctor import check_hub_vault_yaml
        assert check_hub_vault_yaml(str(hub)).status == "PASS"

    def test_a_git_that_stalls_on_the_head_check_warns_instead_of_crashing(self, hub, monkeypatch):
        """vault.yaml reads and parses, then the detached-HEAD probe times out.
        The doctor run must degrade to a WARN, not raise (#883). The read
        itself calls `symbolic-ref` too, so only the later call stalls."""
        import subprocess
        from schist.doctor import check_hub_vault_yaml
        real_run = subprocess.run
        seen = []

        def run(cmd, *a, **kw):
            if "symbolic-ref" in cmd:
                seen.append(cmd)
                if len(seen) > 1:
                    raise subprocess.TimeoutExpired(cmd=cmd, timeout=10)
            return real_run(cmd, *a, **kw)

        monkeypatch.setattr(subprocess, "run", run)
        r = check_hub_vault_yaml(str(hub))
        assert len(seen) == 2, "the stall must hit the probe after the read"
        assert r.status == "WARN", r.message
        assert "detached-HEAD" in r.message and "TimeoutExpired" in r.message
        assert "symbolic-ref HEAD" in r.message

    def test_the_stalled_probe_fix_command_quotes_a_path_with_spaces(self, hub, tmp_path, monkeypatch):
        import subprocess
        from schist.doctor import check_hub_vault_yaml
        spaced = tmp_path / "my hub"
        spaced.symlink_to(hub)
        real_run = subprocess.run
        seen = []

        def run(cmd, *a, **kw):
            if "symbolic-ref" in cmd:
                seen.append(cmd)
                if len(seen) > 1:
                    raise subprocess.TimeoutExpired(cmd=cmd, timeout=10)
            return real_run(cmd, *a, **kw)

        monkeypatch.setattr(subprocess, "run", run)
        r = check_hub_vault_yaml(str(spaced))
        assert r.status == "WARN", r.message
        assert f"--git-dir '{spaced}' symbolic-ref HEAD" in r.message

    def test_a_vault_yaml_that_is_not_utf8_fails(self, hub):
        from schist.doctor import check_hub_vault_yaml
        self._commit_vault_yaml(hub, b"name: v\n# caf\xe9\n")
        r = check_hub_vault_yaml(str(hub))
        assert r.status == "FAIL" and "not valid UTF-8" in r.message

    @pytest.mark.parametrize("data", [
        b"name: v\nparticipants: [\n",                            # not YAML
        b"- just\n- a list\n",                                     # YAML, not an ACL
        b"name: v\nvault_version: 1\nparticipants:\n  - {name: a, type: nope}\n",
    ], ids=["yaml", "list", "bad-participant"])
    def test_a_vault_yaml_the_hook_cannot_parse_fails(self, hub, data, monkeypatch, capsys):
        """The hook goes on from the read to yaml.safe_load and
        parse_vault_data, and any error there refuses every push."""
        from schist.doctor import check_hub_vault_yaml
        from schist.pre_receive import main
        self._commit_vault_yaml(hub, data)
        r = check_hub_vault_yaml(str(hub))
        assert r.status == "FAIL" and "does not parse" in r.message, r.message
        monkeypatch.delenv("GIT_DIR", raising=False)
        monkeypatch.chdir(hub)
        assert main(stdin=["a b refs/heads/main"], identity="alpha",
                    log_path=hub / "r.log", db_path=hub / "rl.sqlite") == 1
        assert capsys.readouterr().err.startswith("REJECTED: failed to load vault.yaml")

    def test_head_naming_a_missing_branch_fails(self, hub):
        import subprocess
        from schist.doctor import check_hub_vault_yaml
        subprocess.run(["git", "--git-dir", str(hub), "symbolic-ref", "HEAD",
                        "refs/heads/master"], check=True)
        r = check_hub_vault_yaml(str(hub))
        assert r.status == "FAIL" and "HEAD names refs/heads/master" in r.message

    def test_a_hub_with_objects_but_no_refs_fails(self, hub):
        import subprocess
        from schist.doctor import check_hub_vault_yaml
        subprocess.run(["git", "--git-dir", str(hub), "update-ref", "-d", "refs/heads/main"],
                       check=True)
        r = check_hub_vault_yaml(str(hub))
        assert r.status == "FAIL" and "the hub has objects but no refs" in r.message

    def test_an_empty_hub_warns_instead_of_failing(self, tmp_path):
        import subprocess
        from schist.doctor import check_hub_vault_yaml
        empty = tmp_path / "empty.git"
        subprocess.run(["git", "init", "-q", "--bare", str(empty)], check=True)
        r = check_hub_vault_yaml(str(empty))
        assert r.status == "WARN" and "accepts every push" in r.message

    def test_no_vault_yaml_warns_that_every_push_is_accepted(self, hub):
        import subprocess
        from schist.doctor import check_hub_vault_yaml
        git = ["git", "--git-dir", str(hub)]
        empty = subprocess.run(git + ["mktree"], input=b"", capture_output=True,
                               check=True).stdout.strip().decode()
        commit = subprocess.run(git + ["-c", "user.name=t", "-c", "user.email=t@example.com",
                                       "commit-tree", empty, "-p", "HEAD", "-m", "e"],
                                capture_output=True, check=True).stdout.strip().decode()
        subprocess.run(git + ["update-ref", "refs/heads/main", commit], check=True)
        r = check_hub_vault_yaml(str(hub))
        assert r.status == "WARN" and "accepts every push" in r.message

    def test_a_detached_head_warns(self, hub):
        import subprocess
        from schist.doctor import check_hub_vault_yaml
        git = ["git", "--git-dir", str(hub)]
        sha = subprocess.run(git + ["rev-parse", "HEAD"], capture_output=True,
                             check=True).stdout.strip().decode()
        subprocess.run(git + ["update-ref", "--no-deref", "HEAD", sha], check=True)
        r = check_hub_vault_yaml(str(hub))
        assert r.status == "WARN" and "HEAD is detached" in r.message

    def _detach(self, hub, branch="main", others=()):
        import subprocess
        git = ["git", "--git-dir", str(hub)]
        sha = subprocess.run(git + ["rev-parse", "HEAD"], capture_output=True,
                             check=True).stdout.strip().decode()
        if branch != "main":
            subprocess.run(git + ["branch", "-m", "main", branch], check=True)
        for name, at in others:
            target = sha if at == "head" else subprocess.run(
                git + ["commit-tree", f"{sha}^{{tree}}", "-p", sha, "-m", "o"],
                capture_output=True, check=True,
                env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
                     "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"}
            ).stdout.strip().decode()
            subprocess.run(git + ["update-ref", f"refs/heads/{name}", target], check=True)
        subprocess.run(git + ["update-ref", "--no-deref", "HEAD", sha], check=True)

    def test_the_detached_head_fix_names_the_branch_the_hub_serves(self, hub):
        """Applying a fix that names refs/heads/main on a hub serving trunk
        made HEAD name a missing branch, and every push was refused."""
        import subprocess
        from schist.doctor import check_hub_vault_yaml
        self._detach(hub, "trunk", others=[("old", "other")])
        r = check_hub_vault_yaml(str(hub))
        assert r.status == "WARN" and "symbolic-ref HEAD refs/heads/trunk`" in r.message
        assert "refs/heads/main" not in r.message
        fix = r.message.split("`")[1]
        subprocess.run(fix, shell=True, check=True)
        assert check_hub_vault_yaml(str(hub)).status == "PASS"

    def test_the_detached_head_fix_lists_branches_when_it_cannot_tell(self, hub):
        from schist.doctor import check_hub_vault_yaml
        self._detach(hub, "trunk", others=[(f"b{i}", "head") for i in range(6)])
        r = check_hub_vault_yaml(str(hub))
        assert r.status == "WARN" and "refs/heads/<branch>" in r.message
        assert "refs/heads/b0" in r.message and "and 2 more" in r.message
        assert "refs/heads/main" not in r.message

    def test_run_doctor_runs_it_for_a_hub(self, hub):
        from schist.doctor import run_doctor
        labels = {r.label: r.status for r in run_doctor(None, None, hub_path=str(hub))}
        assert labels.get("Hub vault.yaml") == "PASS"


class TestDoctorHubWiring:
    def test_run_doctor_includes_hub_check_when_path_given(self, tmp_path, capsys):
        import shutil
        if shutil.which("git") is None:
            import pytest as _pytest
            _pytest.skip("git not available")
        from types import SimpleNamespace
        from schist.sync import init_hub
        from schist.doctor import run_doctor
        hub = tmp_path / "hub.git"
        init_hub(SimpleNamespace(name="v", participant=["alpha"]), str(hub))

        results = run_doctor(None, None, as_json=False, hub_path=str(hub))
        labels = [r.label for r in results]
        assert "Hub ACL drift" in labels
        # #556: the pre-receive check is the write ACL's only guard, and
        # nothing asserted it was WIRED IN — it could have been deleted from
        # run_doctor() entirely and this suite would have stayed green. Verify
        # a real init_hub hub PASSes it, so this covers registration AND the
        # happy path against the actually-installed hook.
        assert "Hub pre-receive hook" in labels
        pr = next(r for r in results if r.label == "Hub pre-receive hook")
        assert pr.status == "PASS", pr.message

    _SCHIST_ENTRY ={"command": "node", "args": ["/opt/schist/mcp-server/dist/index.js"]}

    @staticmethod
    def _node_result(monkeypatch, tmp_path, vault_path, hub="bare", files=None):
        """Run doctor on a host with NO node, return the Node.js result.

        hub: "bare" -> a dir with objects/ (what check_hub_* accept), "plain"
        -> an existing dir that is not a repo, None -> no --hub-path.
        files: {path relative to home: text} MCP configs to write.
        """
        import shutil as _shutil
        from schist.doctor import run_doctor
        home = tmp_path / "home"
        home.mkdir()
        for rel, text in (files or {}).items():
            p = home / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        hub_path = None
        if hub is not None:
            hub_dir = tmp_path / "hub.git"
            hub_dir.mkdir()
            if hub == "bare":
                (hub_dir / "objects").mkdir()
            hub_path = str(hub_dir)
        monkeypatch.setattr("pathlib.Path.home", lambda: home)
        real_which = _shutil.which
        monkeypatch.setattr(
            "schist.doctor.shutil.which",
            lambda name, *a, **k: None if name == "node" else real_which(name, *a, **k))
        results = run_doctor(vault_path, None, as_json=False, hub_path=hub_path)
        return next(r for r in results if r.label == "Node.js")

    def test_hub_only_host_skips_node(self, monkeypatch, tmp_path):
        # A dedicated hub host: --hub-path, no vault, no MCP server.
        # Node is not needed there, so a missing node must not FAIL doctor.
        r = self._node_result(monkeypatch, tmp_path, None)
        assert r.status == "SKIP", r.message
        assert "hub-only" in r.message
        assert "none present" in r.message

    def test_skip_names_the_configs_it_checked(self, monkeypatch, tmp_path):
        # A clean config with no schist entry still allows the SKIP, and the
        # message says which file was looked at.
        r = self._node_result(monkeypatch, tmp_path, None, files={
            ".claude.json": json.dumps({"mcpServers": {"other": {"args": ["x"]}}})})
        assert r.status == "SKIP", r.message
        assert ".claude.json" in r.message

    def test_hub_plus_vault_still_checks_node(self, monkeypatch, tmp_path):
        # A host that is hub AND spoke runs the MCP server: held to the floor.
        vault = tmp_path / "vault"
        vault.mkdir()
        r = self._node_result(monkeypatch, tmp_path, str(vault))
        assert r.status == "FAIL"

    def test_hub_path_that_is_not_a_repo_still_checks_node(self, monkeypatch, tmp_path):
        # A mistyped --hub-path must not switch the check off.
        r = self._node_result(monkeypatch, tmp_path, None, hub="plain")
        assert r.status == "FAIL"

    def test_hub_with_mcp_entry_still_checks_node(self, monkeypatch, tmp_path):
        # No vault passed, but the server is registered: it runs Node here.
        r = self._node_result(monkeypatch, tmp_path, None, files={
            ".claude.json": json.dumps({"mcpServers": {"schist": self._SCHIST_ENTRY}})})
        assert r.status == "FAIL"

    def test_hub_with_malformed_schist_entry_still_checks_node(self, monkeypatch, tmp_path):
        # A present-but-null schist entry is still a registration (#441).
        r = self._node_result(monkeypatch, tmp_path, None, files={
            ".claude.json": json.dumps({"mcpServers": {"schist": None}})})
        assert r.status == "FAIL"

    def test_hub_with_unparseable_config_still_checks_node(self, monkeypatch, tmp_path):
        # Fail closed: a config we cannot read might register the server.
        r = self._node_result(monkeypatch, tmp_path, None, files={
            ".claude.json": '{"mcpServers": {"schist": '})
        assert r.status == "FAIL"

    def test_hub_with_project_scope_entry_still_checks_node(self, monkeypatch, tmp_path):
        r = self._node_result(monkeypatch, tmp_path, None, files={
            ".claude.json": json.dumps({"projects": {"/srv/x": {
                "mcpServers": {"schist": self._SCHIST_ENTRY}}}})})
        assert r.status == "FAIL"

    def test_hub_with_codex_entry_still_checks_node(self, monkeypatch, tmp_path):
        r = self._node_result(monkeypatch, tmp_path, None, files={
            ".codex/config.toml": '[mcp_servers.schist]\ncommand = "node"\n'})
        assert r.status == "FAIL"

    def test_no_hub_no_vault_still_checks_node(self, monkeypatch, tmp_path):
        r = self._node_result(monkeypatch, tmp_path, None, hub=None)
        assert r.status == "FAIL"

    def test_run_doctor_omits_hub_check_without_path(self):
        from schist.doctor import run_doctor
        results = run_doctor(None, None, as_json=False)
        labels = [r.label for r in results]
        assert "Hub ACL drift" not in labels
        assert "Hub pre-receive hook" not in labels


class TestCheckMcpVocabAlignment:
    """#414: the repo pins DEFAULT_CONNECTION_TYPES/DEFAULT_STATUSES against
    default.yaml with a test, but pip CLI and npm MCP server version
    independently — doctor must catch an installed pair that re-skewed
    (the #403 failure mode: MCP rejecting an edge type `schist link`
    accepts on a partial schist.yaml)."""

    @staticmethod
    def _cli_defaults():
        from schist.commands import _load_default_config
        cfg = _load_default_config()
        return list(cfg["connection_types"]), list(cfg["statuses"])

    def _write_dist_with_vocab(self, dist_dir, types, statuses):
        """Stub a tools.js with the named constants in tsc's emitted shape."""
        dist_dir.mkdir(parents=True, exist_ok=True)
        (dist_dir / "index.js").write_text("// stub\n")
        t = ", ".join(f'"{x}"' for x in types)
        s = ", ".join(f'"{x}"' for x in statuses)
        (dist_dir / "tools.js").write_text(
            f"export const DEFAULT_CONNECTION_TYPES = [\n    {t},\n];\n"
            f"export const DEFAULT_STATUSES = [{s}];\n"
        )

    def _write_claude_json(self, tmp_path, dist_dir):
        import json as _json
        (tmp_path / ".claude.json").write_text(_json.dumps({
            "mcpServers": {"schist": {
                "command": "node", "args": [str(dist_dir / "index.js")],
            }}
        }))

    def test_pass_when_vocabularies_match(self, tmp_path, monkeypatch):
        types, statuses = self._cli_defaults()
        dist_dir = tmp_path / "mcp" / "dist"
        self._write_dist_with_vocab(dist_dir, types, statuses)
        self._write_claude_json(tmp_path, dist_dir)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_mcp_vocab_alignment(None)
        assert r.status == "PASS", r.message
        assert "match" in r.message

    def test_order_difference_is_not_a_skew(self, tmp_path, monkeypatch):
        # Membership is what gates writes; a reordered baked list is
        # behaviorally identical and must not warn.
        types, statuses = self._cli_defaults()
        dist_dir = tmp_path / "mcp" / "dist"
        self._write_dist_with_vocab(dist_dir, list(reversed(types)), statuses)
        self._write_claude_json(tmp_path, dist_dir)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_mcp_vocab_alignment(None)
        assert r.status == "PASS", r.message

    def test_warn_when_mcp_dist_misses_references(self, tmp_path, monkeypatch):
        """The exact #403 scenario: an older MCP dist baked the 7-item list
        without `references` while the CLI's default.yaml ships 8."""
        types, statuses = self._cli_defaults()
        assert "references" in types, "test prerequisite: default.yaml ships references"
        stale = [t for t in types if t != "references"]
        dist_dir = tmp_path / "mcp" / "dist"
        self._write_dist_with_vocab(dist_dir, stale, statuses)
        self._write_claude_json(tmp_path, dist_dir)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_mcp_vocab_alignment(None)
        assert r.status == "WARN"
        assert "CLI-only references" in r.message
        assert r.fix is not None and "npm run build" in r.fix

    def test_warn_when_mcp_dist_has_extra_status(self, tmp_path, monkeypatch):
        types, statuses = self._cli_defaults()
        dist_dir = tmp_path / "mcp" / "dist"
        self._write_dist_with_vocab(dist_dir, types, statuses + ["published"])
        self._write_claude_json(tmp_path, dist_dir)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_mcp_vocab_alignment(None)
        assert r.status == "WARN"
        assert "MCP-only published" in r.message

    def test_skip_when_no_mcp_config(self, tmp_path, monkeypatch):
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_mcp_vocab_alignment(None)
        assert r.status == "SKIP"
        assert "no MCP config" in r.message

    def test_skip_when_dist_predates_named_constants(self, tmp_path, monkeypatch):
        """A pre-#410 dist inlined the lists without names — SKIP, not a
        misreported skew."""
        dist_dir = tmp_path / "mcp" / "dist"
        dist_dir.mkdir(parents=True)
        (dist_dir / "index.js").write_text("// stub\n")
        (dist_dir / "tools.js").write_text(
            '// older MCP server\nconst x = ["extends", "supports"];\n'
        )
        self._write_claude_json(tmp_path, dist_dir)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        r = check_mcp_vocab_alignment(None)
        assert r.status == "SKIP"
        assert "not declared" in r.message

    def test_regexes_pin_against_real_tools_ts_source(self):
        """The extraction regexes must match the REAL tools.ts text (the `as
        const` source form) — a refactor of the literals there would
        otherwise silently downgrade the check to SKIP on the next build.
        Runs only in the repo layout (skipped for an installed package)."""
        from schist.doctor import _MCP_DEFAULT_VOCAB_RES, _VOCAB_ENTRY_STRING_RE

        tools_ts = Path(__file__).resolve().parents[2] / "mcp-server" / "src" / "tools.ts"
        if not tools_ts.exists():
            pytest.skip("mcp-server source not present (installed-package run)")
        text = tools_ts.read_text(encoding="utf-8")
        types, statuses = self._cli_defaults()
        m_t = _MCP_DEFAULT_VOCAB_RES["connection_types"].search(text)
        m_s = _MCP_DEFAULT_VOCAB_RES["statuses"].search(text)
        assert m_t and m_s, "named vocab constants not found in tools.ts"
        assert _VOCAB_ENTRY_STRING_RE.findall(m_t.group(1)) == types
        assert _VOCAB_ENTRY_STRING_RE.findall(m_s.group(1)) == statuses

    # -- /review findings on this check ------------------------------------

    def test_extraction_is_linear_on_adversarial_prose_mention(self):
        """/review finding: the sibling checks' `(?::[^=]*)?\\s*=` colon arm
        backtracks quadratically on an `=`-free tail after a prose mention
        ("DEFAULT_STATUSES:") — the memory-#152 O(n²) class. The vocab
        regexes carry no colon arm (the constants are never annotated), so
        this must fail fast. 1M-char probe with a huge CI margin."""
        import time
        from schist.doctor import _MCP_DEFAULT_VOCAB_RES

        text = "// see DEFAULT_STATUSES: keep in sync\n" + " " * 1_000_000
        t0 = time.perf_counter()
        assert _MCP_DEFAULT_VOCAB_RES["statuses"].search(text) is None
        assert time.perf_counter() - t0 < 5.0  # linear is ~ms; huge margin

    def test_prose_mention_cannot_bridge_to_a_wrong_array(self, tmp_path, monkeypatch):
        """/review finding: with a colon arm + DOTALL, a comment mentioning
        the constant name bridged across to the FIRST `= [...]` anywhere
        later, extracting a wrong array (false PASS or false WARN). Pinned:
        the comment mention must be inert and the real definition win."""
        from schist.doctor import _extract_mcp_default_vocab

        dist_dir = tmp_path / "dist"
        dist_dir.mkdir()
        (dist_dir / "tools.js").write_text(
            '// NOTE on DEFAULT_CONNECTION_TYPES: keep in sync with default.yaml\n'
            'const decoy = ["wrong-entry"];\n'
            'export const DEFAULT_CONNECTION_TYPES = ["extends"];\n'
            'export const DEFAULT_STATUSES = ["draft"];\n'
        )
        vocab = _extract_mcp_default_vocab(dist_dir)
        assert vocab == {"connection_types": ["extends"], "statuses": ["draft"]}

    def test_extracts_entries_with_chars_outside_alphanum_hyphen(self, tmp_path):
        """#426: the write-time validator accepts any non-empty, whitespace-free
        token, so a vocab entry like "cites/chapter" or "applies-method-of.v2"
        is legal. The old [A-Za-z0-9_-]+ class captured NOTHING for such an
        entry, so it never entered the comparison set — a genuine CLI↔MCP skew
        on it read as a false PASS. The broadened [^'"\\s]+ class must now
        surface it."""
        from schist.doctor import _extract_mcp_default_vocab

        dist_dir = tmp_path / "dist"
        dist_dir.mkdir()
        (dist_dir / "tools.js").write_text(
            'export const DEFAULT_CONNECTION_TYPES = '
            '["extends", "cites/chapter", "applies-method-of.v2"];\n'
            'export const DEFAULT_STATUSES = ["draft", "in:review"];\n'
        )
        vocab = _extract_mcp_default_vocab(dist_dir)
        assert vocab == {
            "connection_types": ["extends", "cites/chapter", "applies-method-of.v2"],
            "statuses": ["draft", "in:review"],
        }

    @pytest.mark.parametrize("breakage", ["raises", "non_mapping"])
    def test_corrupt_packaged_default_yaml_is_a_FAIL_not_a_crash(
            self, tmp_path, monkeypatch, breakage):
        """/review finding: run_doctor has no per-check exception shield, and
        _load_default_config raises on a corrupt (vs missing) default.yaml —
        the whole diagnostic died with a traceback exactly when the
        'reinstall schist' FAIL is the useful answer."""
        types, statuses = self._cli_defaults()
        dist_dir = tmp_path / "mcp" / "dist"
        self._write_dist_with_vocab(dist_dir, types, statuses)
        self._write_claude_json(tmp_path, dist_dir)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        if breakage == "raises":
            import yaml as _yaml

            def broken():
                raise _yaml.YAMLError("stray tab")
        else:
            def broken():
                return ["not", "a", "mapping"]
        monkeypatch.setattr("schist.commands._load_default_config", broken)
        r = check_mcp_vocab_alignment(None)
        assert r.status == "FAIL"
        assert "packaged default.yaml" in r.message
        assert r.fix is not None and "Reinstall" in r.fix


class TestHubKeyPinning:
    """check_hub_key_pinning (#502)."""

    PIN_ALPHA = ('restrict,command="schist-shell alpha" '
                 'ssh-ed25519 a2V5LW1hdGVyaWFsLWE= alice')
    PIN_BETA = ('restrict,command="schist-shell beta" '
                'ssh-ed25519 a2V5LW1hdGVyaWFsLWI= bob')
    UNPINNED = "ssh-ed25519 a2V5LW1hdGVyaWFsLWM= carol"

    def _make_hub(self, tmp_path, require_pinned=False):
        import shutil
        if shutil.which("git") is None:
            pytest.skip("git not available")
        from types import SimpleNamespace
        from schist.sync import init_hub
        hub = tmp_path / "hub.git"
        init_hub(SimpleNamespace(name="v", participant=["alpha", "beta"]), str(hub))
        if require_pinned:
            from schist import hub_admin

            def enable(d):
                d["security"] = {"require_pinned_identity": True}
                return True

            hub_admin.apply_mutation(hub, enable, "enable pinning")
        return hub

    def test_skip_without_hub_path(self):
        from schist.doctor import check_hub_key_pinning
        assert check_hub_key_pinning(None).status == "SKIP"

    def test_warn_when_authorized_keys_missing(self, tmp_path):
        from schist.doctor import check_hub_key_pinning
        hub = self._make_hub(tmp_path)
        r = check_hub_key_pinning(str(hub), str(tmp_path / "nope"))
        assert r.status == "WARN"
        assert "not found" in r.message

    def test_non_ascii_comment_in_authorized_keys_is_read_under_an_ascii_locale(
        self, tmp_path, run_in_ascii_locale
    ):
        hub = self._make_hub(tmp_path)
        ak = tmp_path / "ak"
        ak.write_bytes((self.PIN_ALPHA + " caf\u00e9\n").encode("utf-8"))
        out = run_in_ascii_locale(
            "import sys; from schist.doctor import check_hub_key_pinning; "
            "r = check_hub_key_pinning(sys.argv[1], sys.argv[2]); print(r.status)",
            str(hub), str(ak),
        )
        assert out.returncode == 0, out.stderr
        assert out.stdout.strip() != "", out.stderr

    def test_warn_says_a_latin1_authorized_keys_is_not_utf8(self, tmp_path):
        from schist.doctor import check_hub_key_pinning
        hub = self._make_hub(tmp_path)
        ak = tmp_path / "ak"
        ak.write_bytes(self.PIN_ALPHA.encode() + b" caf\xe9\n")
        r = check_hub_key_pinning(str(hub), str(ak))
        assert r.status == "WARN"
        assert "not UTF-8" in r.message

    def test_a_lone_cr_inside_a_line_is_not_read_as_a_line_break(self, tmp_path):
        # sshd and `schist hub key` split authorized_keys on "\\n" only; a CR
        # inside a line must not make doctor see an extra, unpinned key.
        from schist.doctor import check_hub_key_pinning
        hub = self._make_hub(tmp_path)
        ak = tmp_path / "ak"
        ak.write_bytes((self.PIN_ALPHA + "\r" + self.UNPINNED + "\n").encode("utf-8"))
        r = check_hub_key_pinning(str(hub), str(ak))
        assert r.status != "FAIL" and "line 2" not in r.message, r.message

    def test_fail_on_unpinned_key_without_enforcement(self, tmp_path):
        from schist.doctor import check_hub_key_pinning
        hub = self._make_hub(tmp_path, require_pinned=False)
        ak = tmp_path / "ak"
        ak.write_text(f"{self.PIN_ALPHA}\n{self.UNPINNED}\n")
        r = check_hub_key_pinning(str(hub), str(ak))
        assert r.status == "FAIL"
        assert "line 2" in r.message

    def test_unpinned_key_with_enforcement_is_warn(self, tmp_path):
        # With enforcement on, pre-receive rejects unpinned pushes, and an
        # unpinned shell key is the normal shape of the admin's login key.
        from schist.doctor import check_hub_key_pinning
        hub = self._make_hub(tmp_path, require_pinned=True)
        ak = tmp_path / "ak"
        ak.write_text(f"{self.PIN_ALPHA}\n{self.PIN_BETA}\n{self.UNPINNED}\n")
        r = check_hub_key_pinning(str(hub), str(ak))
        assert r.status == "WARN"
        assert "shell-capable" in r.message

    def test_warn_when_enforcement_off(self, tmp_path):
        from schist.doctor import check_hub_key_pinning
        hub = self._make_hub(tmp_path, require_pinned=False)
        ak = tmp_path / "ak"
        ak.write_text(f"{self.PIN_ALPHA}\n{self.PIN_BETA}\n")
        r = check_hub_key_pinning(str(hub), str(ak))
        assert r.status == "WARN"
        assert "require_pinned_identity is off" in r.message

    def test_warn_on_unknown_pin_and_unkeyed_participant(self, tmp_path):
        from schist.doctor import check_hub_key_pinning
        hub = self._make_hub(tmp_path, require_pinned=True)
        ak = tmp_path / "ak"
        ghost = self.PIN_ALPHA.replace("schist-shell alpha", "schist-shell ghost")
        ak.write_text(f"{ghost}\n{self.PIN_BETA}\n")
        r = check_hub_key_pinning(str(hub), str(ak))
        assert r.status == "WARN"
        assert "ghost" in r.message
        assert "alpha" in r.message  # participant with no pinned key

    def test_pass_when_all_pinned_and_enforced(self, tmp_path):
        from schist.doctor import check_hub_key_pinning
        hub = self._make_hub(tmp_path, require_pinned=True)
        ak = tmp_path / "ak"
        ak.write_text(f"{self.PIN_ALPHA}\n{self.PIN_BETA}\n")
        r = check_hub_key_pinning(str(hub), str(ak))
        assert r.status == "PASS"


class TestHubSshdAcceptEnv:
    """check_hub_sshd_acceptenv (#502)."""

    def test_sshd_output_that_is_not_utf8_does_not_raise(self, tmp_path, monkeypatch):
        from schist import doctor as doctor_mod
        sshd = tmp_path / "sshd"
        sshd.write_text("#!/bin/sh\nprintf 'include /etc/caf\\351.conf\\n'\nexit 0\n")
        sshd.chmod(0o755)
        monkeypatch.setattr(doctor_mod, "SSHD_BINARY", str(sshd))
        r = doctor_mod.check_hub_sshd_acceptenv("some-hub")
        assert r.status in ("PASS", "WARN")

    def _run(self, tmp_path, monkeypatch, text):
        from schist import doctor as doctor_mod
        cfg = tmp_path / "sshd_config"
        cfg.write_text(text)
        monkeypatch.setattr(doctor_mod, "SSHD_BINARY", "/nonexistent-sshd")
        monkeypatch.setattr(doctor_mod, "SSHD_CONFIG_PATHS", [str(cfg)])
        monkeypatch.setattr(doctor_mod, "SSHD_CONFIG_GLOB",
                            str(tmp_path / "sshd_config.d" / "*.conf"))
        return doctor_mod.check_hub_sshd_acceptenv("some-hub")

    def test_skip_without_hub_path(self):
        from schist.doctor import check_hub_sshd_acceptenv
        assert check_hub_sshd_acceptenv(None).status == "SKIP"

    def test_skip_when_unreadable(self, tmp_path, monkeypatch):
        from schist import doctor as doctor_mod
        monkeypatch.setattr(doctor_mod, "SSHD_BINARY", "/nonexistent-sshd")
        monkeypatch.setattr(doctor_mod, "SSHD_CONFIG_PATHS",
                            [str(tmp_path / "missing")])
        monkeypatch.setattr(doctor_mod, "SSHD_CONFIG_GLOB",
                            str(tmp_path / "none" / "*.conf"))
        assert doctor_mod.check_hub_sshd_acceptenv("hub").status == "SKIP"

    def test_warns_on_schist_acceptenv(self, tmp_path, monkeypatch):
        r = self._run(tmp_path, monkeypatch, "AcceptEnv LANG SCHIST_IDENTITY\n")
        assert r.status == "WARN"
        assert "SCHIST_IDENTITY" in r.message

    def test_warns_on_wildcard_acceptenv(self, tmp_path, monkeypatch):
        r = self._run(tmp_path, monkeypatch, "AcceptEnv *\n")
        assert r.status == "WARN"

    def test_warns_on_schist_glob(self, tmp_path, monkeypatch):
        r = self._run(tmp_path, monkeypatch, "acceptenv SCHIST_*\n")
        assert r.status == "WARN"

    def test_pass_on_benign_acceptenv(self, tmp_path, monkeypatch):
        r = self._run(tmp_path, monkeypatch,
                      "AcceptEnv LANG LC_ALL GIT_PROTOCOL\nPermitRootLogin no\n")
        assert r.status == "PASS"

    def test_warns_on_path_and_git_acceptenv(self, tmp_path, monkeypatch):
        r = self._run(tmp_path, monkeypatch, "AcceptEnv PATH GIT_CONFIG_GLOBAL\n")
        assert r.status == "WARN"
        assert "PATH" in r.message and "GIT_CONFIG_GLOBAL" in r.message

    def test_warns_on_ld_preload_acceptenv(self, tmp_path, monkeypatch):
        r = self._run(tmp_path, monkeypatch, "AcceptEnv LD_PRELOAD PYTHONPATH\n")
        assert r.status == "WARN"


class TestHubKeyPinningWrapperPresence:
    """#513: pinned keys with no resolvable schist-shell = every pinned push
    dies at the forced command — doctor must FAIL, not PASS."""

    PIN = ('restrict,command="schist-shell alpha" '
           'ssh-ed25519 a2V5LW1hdGVyaWFsLWE= alice')

    def _hub(self, tmp_path):
        import shutil as _shutil
        if _shutil.which("git") is None:
            pytest.skip("git not available")
        from types import SimpleNamespace
        from schist.sync import init_hub
        hub = tmp_path / "hub.git"
        init_hub(SimpleNamespace(name="v", participant=["alpha"]), str(hub))
        return hub

    def test_warn_when_wrapper_missing(self, tmp_path, monkeypatch):
        # WARN not FAIL (#524 review): doctor's PATH is neither superset nor
        # subset of sshd's forced-command PATH (~/.ssh/environment install,
        # sudo secure_path), so absence is a strong smell, not proof.
        from schist import doctor as doctor_mod
        hub = self._hub(tmp_path)
        ak = tmp_path / "ak"
        # Pinned key + enforcement on, so the ONLY signal is wrapper-missing.
        from schist import hub_admin
        hub_admin.apply_mutation(
            hub, lambda d: d.__setitem__("security", {"require_pinned_identity": True}) or True, "on")
        ak.write_text(self.PIN + "\n")
        monkeypatch.setattr(doctor_mod.shutil, "which",
                            lambda name: None if name == "schist-shell" else "/usr/bin/x")
        r = doctor_mod.check_hub_key_pinning(str(hub), str(ak))
        assert r.status == "WARN"
        assert "not on this process's PATH" in r.message

    def test_wrapper_present_and_all_pinned_passes(self, tmp_path, monkeypatch):
        from schist import doctor as doctor_mod, hub_admin
        hub = self._hub(tmp_path)
        ak = tmp_path / "ak"
        hub_admin.apply_mutation(
            hub, lambda d: d.__setitem__("security", {"require_pinned_identity": True}) or True, "on")
        ak.write_text(self.PIN + "\n")
        monkeypatch.setattr(doctor_mod.shutil, "which", lambda name: "/usr/local/bin/schist-shell")
        r = doctor_mod.check_hub_key_pinning(str(hub), str(ak))
        assert r.status == "PASS"

    def test_no_wrapper_needed_when_nothing_pinned(self, tmp_path, monkeypatch):
        from schist import doctor as doctor_mod
        hub = self._hub(tmp_path)
        ak = tmp_path / "ak"
        ak.write_text("ssh-ed25519 a2V5LW1hdGVyaWFsLWE= plain\n")
        monkeypatch.setattr(doctor_mod.shutil, "which",
                            lambda name: None if name == "schist-shell" else "/usr/bin/x")
        r = doctor_mod.check_hub_key_pinning(str(hub), str(ak))
        assert r.status != "PASS"  # unpinned key, enforcement off -> FAIL path
        assert "schist-shell forced" in r.message


class TestAcceptEnvGlobs:
    """#523: sshd AcceptEnv tokens are patterns — GIT* forwards GIT_EXEC_PATH
    just like GIT_* does."""

    @pytest.mark.parametrize("tok", [
        "GIT*", "GIT_*", "SCHIST*", "*IDENTITY", "LD*", "PYTHON*", "PA?H", "G*",
        # Prefix-family globs with no matching representative in
        # _ACCEPTENV_DANGEROUS — these slipped through when the glob branch
        # only fnmatched the representative list (#524 review finding 3).
        "LD_AU*", "GIT_T*", "GIT_O*", "GIT_D*", "GIT_N*", "DYLD_*",
        # A GIT_ glob is flagged conservatively: only the exact GIT_PROTOCOL
        # is carved out, so a broad git-family glob gets a WARN.
        "GIT_PROTO*",
        # Kept by schist-shell's keep-list, so forwarding them reaches git
        # and the hook.
        "HOME", "VIRTUAL_ENV", "HO*", "VIRTUAL*",
    ])
    def test_dangerous_globs_flagged(self, tok):
        from schist.doctor import _acceptenv_offender
        assert _acceptenv_offender(tok) is True

    @pytest.mark.parametrize("tok", ["GIT_PROTOCOL", "LANG", "LC_*", "TERM*",
                                     "COLORTERM", "NO_COLOR"])
    def test_benign_tokens_pass(self, tok):
        from schist.doctor import _acceptenv_offender
        assert _acceptenv_offender(tok) is False


class TestCheckMcpCliSpawn:
    """#560: mcp-server/src/tools.ts spawns `schist` / `schist-ingest` BY BARE
    NAME, resolved against the spawning client's PATH. A GUI/launchd-launched
    client never reads the login shell's rc files, so a CLI in ~/.local/bin is
    unreachable and every background push dies with `spawn schist ENOENT` —
    while doctor, running in the login shell, reported everything green.
    """

    GUI_PATH_FIXTURE = "/usr/bin:/bin:/usr/sbin:/sbin"

    def _client(self, home, env=None, *, shape="mcpServers", name="schist"):
        """Write one MCP client config under a fake home; return its path."""
        stub = home / "fake-mcp" / "dist" / "index.js"
        stub.parent.mkdir(parents=True, exist_ok=True)
        stub.write_text("// stub\n")
        entry = {"command": "node", "args": [str(stub)]}
        if env is not None:
            entry["env"] = env
        if shape == "mcpServers":
            path = home / ".claude.json"
            path.write_text(json.dumps({"mcpServers": {name: entry}}))
        else:
            # Claude Science's list-of-servers registry.
            path = home / ".claude-science" / "mcp" / "local-mcp.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            entry["name"] = name
            path.write_text(json.dumps({"servers": [entry]}))
        return path

    def _fake_bin(self, tmp_path, name):
        """An executable that exists but is NOT on the GUI PATH."""
        d = tmp_path / "localbin"
        d.mkdir(exist_ok=True)
        b = d / name
        b.write_text("#!/bin/sh\nexit 0\n")
        b.chmod(0o755)
        return b

    def _run(self, monkeypatch, home, gui_path=None):
        from schist.doctor import check_mcp_cli_spawn
        monkeypatch.setattr("pathlib.Path.home", lambda: home)
        monkeypatch.setattr("schist.doctor._gui_launch_path",
                            lambda: gui_path if gui_path is not None else self.GUI_PATH_FIXTURE)
        return check_mcp_cli_spawn(None)

    def test_skips_when_no_client_config(self, tmp_path, monkeypatch):
        r = self._run(monkeypatch, tmp_path)
        assert r.status == "SKIP"

    def test_fails_when_unpinned_and_not_on_gui_path(self, tmp_path, monkeypatch):
        """The production failure: bare name + GUI PATH that lacks ~/.local/bin."""
        self._client(tmp_path)
        r = self._run(monkeypatch, tmp_path)
        assert r.status == "FAIL"
        assert "SCHIST_BIN is not pinned" in r.message
        assert "SCHIST_INGEST_BIN is not pinned" in r.message

    def test_passes_when_pinned_to_absolute_paths(self, tmp_path, monkeypatch):
        """Pinning is the remedy — it must actually flip the verdict."""
        s = self._fake_bin(tmp_path, "schist")
        i = self._fake_bin(tmp_path, "schist-ingest")
        self._client(tmp_path, env={"SCHIST_BIN": str(s), "SCHIST_INGEST_BIN": str(i)})
        r = self._run(monkeypatch, tmp_path)
        assert r.status == "PASS", r.message

    def test_fails_when_pin_points_at_nothing(self, tmp_path, monkeypatch):
        """A pin to a deleted/renamed binary is a break, not a pass."""
        self._client(tmp_path, env={
            "SCHIST_BIN": str(tmp_path / "gone" / "schist"),
            "SCHIST_INGEST_BIN": str(tmp_path / "gone" / "schist-ingest"),
        })
        r = self._run(monkeypatch, tmp_path)
        assert r.status == "FAIL"
        assert "does not resolve to an executable" in r.message

    def test_fails_when_pin_exists_but_is_not_executable(self, tmp_path, monkeypatch):
        """git SKIPS a non-executable hook and continues (#545); spawn ENOENTs
        on a non-executable binary. Existence is not enough."""
        d = tmp_path / "localbin"
        d.mkdir()
        for n in ("schist", "schist-ingest"):
            (d / n).write_text("#!/bin/sh\nexit 0\n")
            (d / n).chmod(0o644)
        self._client(tmp_path, env={"SCHIST_BIN": str(d / "schist"),
                                    "SCHIST_INGEST_BIN": str(d / "schist-ingest")})
        r = self._run(monkeypatch, tmp_path)
        assert r.status == "FAIL"
        assert "does not resolve to an executable" in r.message

    def test_empty_pin_is_treated_as_unpinned(self, tmp_path, monkeypatch):
        """Parity with schistCliBin: `process.env.SCHIST_BIN?.trim() || binName`
        falls back to the bare name for empty AND whitespace values, so an
        exported-but-empty var must not be reported as a pin (#123 comment)."""
        self._client(tmp_path, env={"SCHIST_BIN": "", "SCHIST_INGEST_BIN": "   "})
        r = self._run(monkeypatch, tmp_path)
        assert r.status == "FAIL"
        assert "is not pinned" in r.message
        # Must not claim the empty string failed to resolve as a path.
        assert "does not resolve to an executable" not in r.message

    def test_passes_when_binaries_live_on_the_gui_path(self, tmp_path, monkeypatch):
        """No pin needed when the install is somewhere launchd already looks."""
        d = tmp_path / "usrlocalbin"
        d.mkdir()
        for n in ("schist", "schist-ingest"):
            (d / n).write_text("#!/bin/sh\nexit 0\n")
            (d / n).chmod(0o755)
        self._client(tmp_path)
        r = self._run(monkeypatch, tmp_path, gui_path=str(d))
        assert r.status == "PASS", r.message

    def test_discovers_claude_science_servers_list_shape(self, tmp_path, monkeypatch):
        """Claude Science's registry is `{"servers": [...]}`, not `mcpServers`,
        and was invisible to every doctor check before #560 — which is why the
        client that kept breaking was the one nothing validated."""
        self._client(tmp_path, shape="servers", name="schist-vault")
        r = self._run(monkeypatch, tmp_path)
        assert r.status == "FAIL"
        assert "schist-vault" in r.message
        assert "local-mcp.json" in r.message

    def test_reports_every_broken_client_not_just_the_first(self, tmp_path, monkeypatch):
        """check_mcp_config stops at the first entry; a per-client
        misconfiguration only shows up if every client is audited."""
        self._client(tmp_path)
        self._client(tmp_path, shape="servers", name="schist-vault")
        r = self._run(monkeypatch, tmp_path)
        assert r.status == "FAIL"
        assert "2 MCP client entries" in r.message

    def test_malformed_configs_degrade_without_raising(self, tmp_path, monkeypatch):
        """run_doctor has no per-check exception shield (#437, #441): a
        null/list/scalar config must degrade, never abort the whole run.

        `status in (...)` would have been a vacuous assertion — it is satisfied
        by every possible verdict, so it only ever caught a raise. The null and
        list files must be SKIPPED while the one well-formed entry beside them
        is still audited, which pins both halves.
        """
        (tmp_path / ".claude.json").write_text("null")
        (tmp_path / ".claude").mkdir()
        (tmp_path / ".claude" / "settings.json").write_text("[1, 2, 3]")
        (tmp_path / ".claude-science" / "mcp").mkdir(parents=True)
        (tmp_path / ".claude-science" / "mcp" / "local-mcp.json").write_text(
            json.dumps({"servers": [None, {"name": "schist-vault"}]}))
        r = self._run(monkeypatch, tmp_path)
        assert r.status == "FAIL", r.message
        # the sole survivable entry was audited...
        assert "schist-vault" in r.message
        # ...and exactly one, so the junk files contributed no phantom entries.
        assert "1 MCP client entry" in r.message

    def test_non_dict_env_does_not_raise(self, tmp_path, monkeypatch):
        """`"env": "oops"` is valid JSON in an invalid shape — the same #441
        crash class one level down from the server entry."""
        stub = tmp_path / "fake-mcp" / "dist" / "index.js"
        stub.parent.mkdir(parents=True)
        stub.write_text("// stub\n")
        (tmp_path / ".claude.json").write_text(json.dumps({
            "mcpServers": {"schist": {"command": "node", "args": [str(stub)],
                                      "env": "oops"}}}))
        r = self._run(monkeypatch, tmp_path)
        assert r.status == "FAIL"
        assert "is not pinned" in r.message

    def test_relative_pin_is_reported_as_relative(self, tmp_path, monkeypatch):
        """spawn() resolves a separator-bearing value against the CHILD's cwd
        (vaultRoot), not doctor's — so a relative pin cannot be verified here
        and must not be silently checked against the wrong base."""
        self._client(tmp_path, env={"SCHIST_BIN": "./bin/schist",
                                    "SCHIST_INGEST_BIN": "./bin/schist-ingest"})
        r = self._run(monkeypatch, tmp_path)
        assert r.status == "FAIL"
        assert "RELATIVE path" in r.message
        assert "does not resolve to an executable" not in r.message

    def test_relative_pin_is_not_resolved_against_doctors_cwd(self, tmp_path, monkeypatch):
        """The guard the previous test does NOT reach.

        `./bin/schist` that exists relative to DOCTOR's cwd would resolve to a
        real executable here and report PASS, while spawn() resolves the same
        string against the child's cwd (vaultRoot) and finds nothing. Without
        the is_absolute() guard this is a false PASS on the one condition the
        check exists to catch. Verified by reverting the guard: the message-only
        assertion in the sibling test still passed, this one does not.
        """
        cwd = tmp_path / "elsewhere" / "bin"
        cwd.mkdir(parents=True)
        for n in ("schist", "schist-ingest"):
            (cwd / n).write_text("#!/bin/sh\nexit 0\n")
            (cwd / n).chmod(0o755)
        self._client(tmp_path, env={"SCHIST_BIN": "./bin/schist",
                                    "SCHIST_INGEST_BIN": "./bin/schist-ingest"})
        monkeypatch.chdir(tmp_path / "elsewhere")
        r = self._run(monkeypatch, tmp_path)
        assert r.status == "FAIL", r.message
        assert "RELATIVE path" in r.message

    def test_confstr_absence_does_not_raise(self, monkeypatch):
        """os.confstr does not EXIST on Windows, and an AttributeError in a
        check aborts the entire doctor run (#437, #441)."""
        import schist.doctor as d
        monkeypatch.setattr(d.sys, "platform", "win32")
        monkeypatch.delattr(d.os, "confstr", raising=False)
        assert d._gui_launch_path() == d._GUI_FALLBACK_PATH

    def test_remedy_never_names_an_ephemeral_uv_path(self, tmp_path, monkeypatch):
        """The remedy is written into a config by hand, so it must name a path
        that survives: doctor is routinely run under `uv run --with ./cli`,
        whose PATH prepends ~/.cache/uv/archive-v0/<hash>/bin. Pinning that is
        a config that breaks at the next cache eviction."""
        from schist.doctor import _stable_cli_path
        ephemeral = tmp_path / ".cache" / "uv" / "archive-v0" / "abc" / "bin"
        ephemeral.mkdir(parents=True)
        b = ephemeral / "schist"
        b.write_text("#!/bin/sh\nexit 0\n")
        b.chmod(0o755)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        monkeypatch.setattr("shutil.which", lambda n, path=None: str(b) if n == "schist" else None)
        assert _stable_cli_path("schist") is None

    def test_stable_path_prefers_local_bin(self, tmp_path, monkeypatch):
        from schist.doctor import _stable_cli_path
        lb = tmp_path / ".local" / "bin"
        lb.mkdir(parents=True)
        b = lb / "schist"
        b.write_text("#!/bin/sh\nexit 0\n")
        b.chmod(0o755)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        assert _stable_cli_path("schist") == str(b)

    def test_wired_into_run_doctor(self, tmp_path, monkeypatch):
        """#556's lesson: a check nothing asserts is REGISTERED can be deleted
        from run_doctor() with the suite green. Assert the label is present and
        carries a real verdict, not merely that no expected label is missing."""
        from schist.doctor import run_doctor
        self._client(tmp_path)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        monkeypatch.setattr("schist.doctor._gui_launch_path", lambda: self.GUI_PATH_FIXTURE)
        results = run_doctor(None, None, as_json=False)
        labels = [r.label for r in results]
        assert "MCP CLI spawn" in labels
        r = next(x for x in results if x.label == "MCP CLI spawn")
        assert r.status == "FAIL", r.message


class TestCheckMemoryDbPath:
    """#565: cross-project memory defaulted to ~/.openclaw/memory/agent-state.db.
    `.openclaw` is not a schist directory — the name arrived with the memory-v2
    slice and nothing else on a spoke writes there. The server now creates the
    DB under ~/.schist/ but still READS an existing legacy file, so an upgrade
    never makes recorded entries invisible; doctor is what surfaces the move.
    """

    def _run(self, monkeypatch, home):
        from schist.doctor import check_memory_db_path
        monkeypatch.setattr("pathlib.Path.home", lambda: home)
        monkeypatch.delenv("SCHIST_MEMORY_DB", raising=False)
        return check_memory_db_path(None)

    def _seed_db(self, path, rows=3, table="agent_memory"):
        path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(path))
        con.execute(f"CREATE TABLE {table}(id INTEGER PRIMARY KEY, content TEXT)")
        con.executemany(f"INSERT INTO {table}(content) VALUES (?)",
                        [(f"e{i}",) for i in range(rows)])
        con.commit()
        con.close()

    def test_clean_machine_reports_canonical(self, tmp_path, monkeypatch):
        r = self._run(monkeypatch, tmp_path)
        assert r.status == "PASS"
        assert ".schist" in r.message
        assert ".openclaw" not in r.message

    def test_legacy_only_warns_and_counts_entries(self, tmp_path, monkeypatch):
        self._seed_db(tmp_path / ".openclaw" / "memory" / "agent-state.db", rows=7)
        r = self._run(monkeypatch, tmp_path)
        assert r.status == "WARN"
        assert "7 entries" in r.message
        # The remedy must be the verified one: .backup to a temp name in the
        # DESTINATION dir, then an atomic rename. A plain `mv` of the .db would
        # strand the -wal, and `cp` mid-write yields a torn file.
        assert ".backup" in r.fix
        assert ".agent-state.db.new" in r.fix
        assert "mv " in r.fix

    def test_cleanup_removes_only_the_legacy_db_files_not_the_directory(self, tmp_path, monkeypatch):
        """`~/.openclaw` is OpenClaw's own directory on hosts that run it
        (agents/, identity/, workspace/, openclaw.json). The cleanup step must
        name the memory DB and its -wal/-shm, never the directory around it."""
        legacy = tmp_path / ".openclaw" / "memory" / "agent-state.db"
        self._seed_db(legacy, rows=2)
        legacy_only = self._run(monkeypatch, tmp_path)
        self._seed_db(tmp_path / ".schist" / "memory" / "agent-state.db", rows=2)
        both = self._run(monkeypatch, tmp_path)
        openclaw_dir = str(tmp_path / ".openclaw")
        for r in (legacy_only, both):
            assert f"{legacy}-wal" in r.fix and f"{legacy}-shm" in r.fix, r.fix
            for token in r.fix.split():
                assert token.rstrip(".,;") not in (openclaw_dir, openclaw_dir + "/"), r.fix

    def test_both_present_warns_that_legacy_entries_are_unreachable(self, tmp_path, monkeypatch):
        self._seed_db(tmp_path / ".openclaw" / "memory" / "agent-state.db", rows=5)
        self._seed_db(tmp_path / ".schist" / "memory" / "agent-state.db", rows=5)
        r = self._run(monkeypatch, tmp_path)
        assert r.status == "WARN"
        assert "unreachable" in r.message

    def test_both_present_also_names_the_clients_that_do_not_pin(self, tmp_path, monkeypatch):
        """#577: the pin diagnosis was in the fix text of the both-exist WARN but
        not in its message, so the user who migrated halfway saw the remedy
        without being told why it matters. Parity with the legacy-only WARN."""
        monkeypatch.setattr("schist.doctor._unpinned_memory_db_clients",
                            lambda vault_path: ["Claude Desktop"])
        self._seed_db(tmp_path / ".openclaw" / "memory" / "agent-state.db", rows=5)
        self._seed_db(tmp_path / ".schist" / "memory" / "agent-state.db", rows=5)
        r = self._run(monkeypatch, tmp_path)
        assert r.status == "WARN"
        assert "Claude Desktop" in r.message
        assert "do not pin SCHIST_MEMORY_DB" in r.message
        assert "Pin \"SCHIST_MEMORY_DB\"" in r.fix

    def test_legacy_only_and_both_present_carry_the_same_pin_note(self, tmp_path, monkeypatch):
        """The two WARN branches must not drift again."""
        monkeypatch.setattr("schist.doctor._unpinned_memory_db_clients",
                            lambda vault_path: ["Claude Desktop", "Cursor"])
        self._seed_db(tmp_path / ".openclaw" / "memory" / "agent-state.db", rows=1)
        legacy_only = self._run(monkeypatch, tmp_path)
        self._seed_db(tmp_path / ".schist" / "memory" / "agent-state.db", rows=1)
        both = self._run(monkeypatch, tmp_path)
        from schist.doctor import _memory_pin_clause
        pin_msg, _ = _memory_pin_clause(None, tmp_path / ".schist" / "memory" / "agent-state.db")
        assert pin_msg and pin_msg in legacy_only.message and pin_msg in both.message

    def test_pin_fix_gives_this_hosts_physical_canonical_path(self, tmp_path, monkeypatch):
        """The pin is per host (each host's own MCP config), so the fix prints
        the literal value to paste. It is the canonical path even while the
        legacy DB is live — pinning the legacy path would freeze the client on
        it — and it is resolved through symlinks, so a home reached by an
        alias (HPC: /home/<u> -> /orcd/home/...) yields the physical path."""
        monkeypatch.setattr("schist.doctor._unpinned_memory_db_clients",
                            lambda vault_path: ["schist"])
        real_home = tmp_path / "physical" / "home"
        real_home.mkdir(parents=True)
        alias = tmp_path / "alias-home"
        alias.symlink_to(real_home)
        expected = f'"SCHIST_MEMORY_DB": "{real_home / ".schist" / "memory" / "agent-state.db"}"'

        clean = self._run(monkeypatch, alias)
        self._seed_db(alias / ".openclaw" / "memory" / "agent-state.db", rows=1)
        legacy_only = self._run(monkeypatch, alias)
        self._seed_db(alias / ".schist" / "memory" / "agent-state.db", rows=1)
        both = self._run(monkeypatch, alias)
        for r in (clean, legacy_only, both):
            assert expected in (r.fix or ""), r.fix
            pin = (r.fix or "").split('Pin "SCHIST_MEMORY_DB"', 1)[1]
            assert str(alias) not in pin, r.fix

    def test_both_present_without_unpinned_clients_has_no_pin_note(self, tmp_path, monkeypatch):
        monkeypatch.setattr("schist.doctor._unpinned_memory_db_clients",
                            lambda vault_path: [])
        self._seed_db(tmp_path / ".openclaw" / "memory" / "agent-state.db", rows=1)
        self._seed_db(tmp_path / ".schist" / "memory" / "agent-state.db", rows=1)
        r = self._run(monkeypatch, tmp_path)
        assert "do not pin" not in r.message and "Pin " not in (r.fix or "")

    def test_unreadable_legacy_db_does_not_raise(self, tmp_path, monkeypatch):
        """run_doctor has no per-check exception shield (#437, #441). A file at
        the legacy path that is not a SQLite DB at all must still WARN."""
        p = tmp_path / ".openclaw" / "memory" / "agent-state.db"
        p.parent.mkdir(parents=True)
        p.write_text("this is not a database\n")
        r = self._run(monkeypatch, tmp_path)
        assert r.status == "WARN"
        # A bare `"entries" not in message` would be satisfied by the prose
        # ("...never hides recorded entries") — the assertion has to name the
        # parenthesised count specifically, or it passes for the wrong reason.
        import re as _re
        assert _re.search(r"\(\d+ entries\)", r.message) is None, r.message

    def test_legacy_db_without_agent_memory_table_does_not_raise(self, tmp_path, monkeypatch):
        p = tmp_path / ".openclaw" / "memory" / "agent-state.db"
        self._seed_db(p, rows=2, table="something_else")
        r = self._run(monkeypatch, tmp_path)
        assert r.status == "WARN"

    def test_override_pins_the_path(self, tmp_path, monkeypatch):
        from schist.doctor import check_memory_db_path
        self._seed_db(tmp_path / ".openclaw" / "memory" / "agent-state.db")
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        monkeypatch.setenv("SCHIST_MEMORY_DB", "/srv/memory.db")
        r = check_memory_db_path(None)
        assert r.status == "PASS"
        assert "/srv/memory.db" in r.message

    def test_empty_override_is_unset(self, tmp_path, monkeypatch):
        """Parity with memoryDbPath's `?.trim() ||` — an exported-but-empty
        value means unset, so doctor must not report a pin of ""."""
        from schist.doctor import check_memory_db_path
        self._seed_db(tmp_path / ".openclaw" / "memory" / "agent-state.db")
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        monkeypatch.setenv("SCHIST_MEMORY_DB", "   ")
        r = check_memory_db_path(None)
        assert r.status == "WARN"
        assert "pinned" not in r.message

    def test_mirror_matches_the_typescript_literals(self):
        """Duplicated per-language constants drift (#339). The server owns the
        resolution; this mirror only feeds the message and remedy, so it must
        be pinned against the source of truth."""
        from schist.doctor import MEMORY_DB_RELPATH, LEGACY_MEMORY_DB_RELPATH
        src = Path(__file__).resolve().parents[2] / "mcp-server" / "src" / "sqlite-reader.ts"
        if not src.exists():
            import pytest as _pytest
            _pytest.skip("mcp-server source not present (installed-wheel run)")
        text = src.read_text(encoding="utf-8")
        for name, relpath in (("MEMORY_DB_RELPATH", MEMORY_DB_RELPATH),
                             ("LEGACY_MEMORY_DB_RELPATH", LEGACY_MEMORY_DB_RELPATH)):
            declared = ", ".join(f'"{part}"' for part in relpath)
            assert f"export const {name} = [{declared}]" in text, (
                f"{name} mirror {relpath} does not match sqlite-reader.ts")

    def _client(self, home, env=None, name="schist"):
        stub = home / "fake-mcp" / "dist" / "index.js"
        stub.parent.mkdir(parents=True, exist_ok=True)
        stub.write_text("// stub\n")
        entry = {"command": "node", "args": [str(stub)]}
        if env is not None:
            entry["env"] = env
        (home / ".claude.json").write_text(json.dumps({"mcpServers": {name: entry}}))

    def test_reports_clients_that_do_not_pin_the_memory_db(self, tmp_path, monkeypatch):
        """#564: memoryDbPath() derives from os.homedir(), so a client whose
        sandbox remaps $HOME resolves a PRIVATE memory DB no other agent can
        read — 14 entries on one side, 256 on the other, no error either way.
        Pinning is the only prevention, so doctor states which clients don't."""
        self._client(tmp_path)
        r = self._run(monkeypatch, tmp_path)
        assert "do not pin SCHIST_MEMORY_DB" in r.message
        assert "SCHIST_MEMORY_DB" in (r.fix or "")

    def test_pinned_client_is_not_reported(self, tmp_path, monkeypatch):
        self._client(tmp_path, env={"SCHIST_MEMORY_DB": "/srv/agent-state.db"})
        r = self._run(monkeypatch, tmp_path)
        assert "do not pin" not in r.message

    def test_empty_pin_counts_as_unpinned(self, tmp_path, monkeypatch):
        """Parity with the server's `?.trim() ||`: exported-but-empty is unset,
        so reporting it as a pin would describe protection that isn't there."""
        self._client(tmp_path, env={"SCHIST_MEMORY_DB": "   "})
        r = self._run(monkeypatch, tmp_path)
        assert "do not pin SCHIST_MEMORY_DB" in r.message

    def test_unpinned_clients_alone_do_not_escalate_to_warn(self, tmp_path, monkeypatch):
        """Deliberately NOT a WARN trigger. Most deployments have no sandboxed
        client, and warning all of them about a hazard they don't have is how a
        health report teaches people to stop reading it. A live fork is caught
        where it matters — add_memory returns the db it wrote to."""
        self._client(tmp_path)  # unpinned, but no legacy DB present
        r = self._run(monkeypatch, tmp_path)
        assert r.status == "PASS", r.message
        assert "do not pin SCHIST_MEMORY_DB" in r.message

    def test_wired_into_run_doctor(self, tmp_path, monkeypatch):
        """A check nothing asserts is registered can be deleted from
        run_doctor() with the suite green (#556)."""
        from schist.doctor import run_doctor
        self._seed_db(tmp_path / ".openclaw" / "memory" / "agent-state.db", rows=4)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        monkeypatch.delenv("SCHIST_MEMORY_DB", raising=False)
        results = run_doctor(None, None, as_json=False)
        labels = [r.label for r in results]
        assert "Memory DB path" in labels
        r = next(x for x in results if x.label == "Memory DB path")
        assert r.status == "WARN", r.message


class TestHubHookRemedyLeadsWithTheRightAction:
    """#572: check_hub_pre_receive_hook has two FAIL paths sharing one remedy
    generator, and the shared text opened with `chmod +x`. For the
    "executable but EMPTY" verdict that is the one action the check had just
    confirmed was already done — the #553 defect (a remedy naming an action
    that cannot fix the condition) in a softer form, in the same function that
    fixed it.

    Also covers the two remedy branches #559 left untested, both of which
    print an ASSERTED cause.
    """

    @staticmethod
    def _bare(tmp_path, name="hub.git"):
        import subprocess, shutil
        if shutil.which("git") is None:
            pytest.skip("git not available")
        h = tmp_path / name
        subprocess.run(["git", "init", "--bare", "-q", str(h)], check=True)
        return h

    def _hook(self, hub, body, mode):
        k = hub / "hooks" / "pre-receive"
        k.parent.mkdir(exist_ok=True)
        k.write_text(body)
        k.chmod(mode)
        return k

    def test_empty_hook_remedy_does_not_open_with_chmod(self, tmp_path):
        from schist.doctor import check_hub_pre_receive_hook
        hub = self._bare(tmp_path)
        self._hook(hub, "", 0o755)
        r = check_hub_pre_receive_hook(str(hub))
        assert r.status == "FAIL"
        assert "EMPTY" in r.message
        # The bit is already set; leading with chmod sends the admin to do
        # nothing and lose confidence in the rest of the remedy.
        assert not r.fix.startswith("`chmod +x"), r.fix
        assert "chmod" not in r.fix, r.fix
        assert "schist.pre_receive" in r.fix

    def test_non_executable_hook_remedy_still_opens_with_chmod(self, tmp_path):
        """The other direction: for the branch where chmod IS the fix, it must
        stay first — otherwise this change just moves the defect."""
        from schist.doctor import check_hub_pre_receive_hook
        hub = self._bare(tmp_path)
        self._hook(hub, "#!/usr/bin/env python3\nimport schist.pre_receive\n", 0o644)
        r = check_hub_pre_receive_hook(str(hub))
        assert r.status == "FAIL"
        assert r.fix.startswith("`chmod +x"), r.fix

    def test_empty_core_hookspath_remedy_states_that_cause(self, tmp_path):
        """#559 left this untested while it ASSERTS a cause. The assertion is
        only sound because _hub_hook_fix tests `error` before `hooks_dir is
        None`, and _hooks_dir's contract is that dir=None with no error means
        exactly an empty core.hooksPath — a distinction (set-but-empty vs
        unset) that has already produced one real bug here."""
        import subprocess
        from schist.doctor import check_hub_pre_receive_hook
        hub = self._bare(tmp_path)
        subprocess.run(["git", "--git-dir", str(hub), "config", "core.hooksPath", ""],
                       check=True)
        r = check_hub_pre_receive_hook(str(hub))
        assert r.status == "FAIL"
        assert "core.hooksPath is set to an empty value" in r.fix
        assert "--unset core.hooksPath" in r.fix
        # Must NOT claim a specific hook file when git reads none.
        assert "chmod" not in r.fix

    def test_unreadable_repo_remedy_blames_readability_not_the_hook(self, tmp_path):
        """The `error` branch — the safe.directory case, which is the NORMAL
        situation for an admin scanning another user's hub."""
        from schist.doctor import _hub_hook_fix
        fix = _hub_hook_fix(tmp_path / "hub.git", None, None, "fatal: detected dubious ownership")
        assert "git repository readable by this user" in fix
        assert "chmod" not in fix
        assert "core.hooksPath is set to an empty value" not in fix

    def test_redirect_clause_is_appended_to_both_shapes(self, tmp_path):
        """core.hooksPath redirect must be stated whichever remedy is chosen —
        installing the hook in the default directory would be useless."""
        from schist.doctor import _hub_hook_fix
        elsewhere = tmp_path / "elsewhere"
        for empty in (True, False):
            fix = _hub_hook_fix(tmp_path / "hub.git", elsewhere, str(elsewhere), None,
                                empty=empty)
            assert str(elsewhere) in fix, (empty, fix)
            assert "core.hooksPath" in fix, (empty, fix)
class TestMcpDiscoveryAgreement:
    """#569: #561 shared `_mcp_config_candidates` (the FILE LIST) between the
    MCP checks and its commit message claimed discovery was shared. Entry
    PARSING was not: check_mcp_config still understood only
    `{"mcpServers": {...}}` and skipped Claude Science's `{"servers": [...]}`
    registry, so a user whose only client is Claude Science got two checks
    contradicting each other in one doctor run — `MCP CLI spawn` PASS naming
    the entry, `MCP` WARN "no schist entry found".

    The invariant is agreement, not merely "parses the shape". Testing only
    the shape would pass again the next time a third format appears and one
    caller learns it.
    """

    def _science_only(self, home, name="schist-vault"):
        stub = home / "fake-mcp" / "dist" / "index.js"
        stub.parent.mkdir(parents=True, exist_ok=True)
        stub.write_text("// stub\n")
        cfg = home / ".claude-science" / "mcp" / "local-mcp.json"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(json.dumps({"servers": [{
            "name": name, "command": "node", "args": [str(stub)],
            "env": {"SCHIST_BIN": "/bin/sh", "SCHIST_INGEST_BIN": "/bin/sh"},
        }]}))
        return cfg

    def test_check_mcp_config_finds_a_science_only_entry(self, tmp_path, monkeypatch):
        from schist.doctor import check_mcp_config
        self._science_only(tmp_path)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        with patch("schist.doctor._auto_detect_mcp_path", return_value=None):
            r = check_mcp_config(None)
        assert r.status == "PASS", r.message
        assert "schist-vault" in r.message

    def test_the_two_mcp_checks_never_disagree_about_presence(self, tmp_path, monkeypatch):
        """The actual regression: one check PASSes naming the entry while the
        other reports it absent. Assert agreement on PRESENCE, which is the
        only thing both are entitled to an opinion about."""
        from schist.doctor import check_mcp_config, check_mcp_cli_spawn
        self._science_only(tmp_path)
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        monkeypatch.setattr("schist.doctor._gui_launch_path", lambda: "/bin")
        with patch("schist.doctor._auto_detect_mcp_path", return_value=None):
            cfg_result = check_mcp_config(None)
            spawn_result = check_mcp_cli_spawn(None)
        cfg_says_absent = "no schist entry" in cfg_result.message
        spawn_says_absent = spawn_result.status == "SKIP"
        assert cfg_says_absent == spawn_says_absent, (
            f"contradiction: MCP={cfg_result.status}/{cfg_result.message[:60]!r} "
            f"vs spawn={spawn_result.status}/{spawn_result.message[:60]!r}")
        assert not cfg_says_absent

    def test_agreement_also_holds_when_nothing_is_configured(self, tmp_path, monkeypatch):
        """Agreement must hold in the absent direction too, or the assertion
        above could be satisfied by a check that always claims presence."""
        from schist.doctor import check_mcp_config, check_mcp_cli_spawn
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        monkeypatch.setattr("schist.doctor._gui_launch_path", lambda: "/bin")
        with patch("schist.doctor._auto_detect_mcp_path", return_value=None):
            cfg_result = check_mcp_config(None)
            spawn_result = check_mcp_cli_spawn(None)
        assert "no schist entry" in cfg_result.message
        assert spawn_result.status == "SKIP"

    def test_a_null_schist_entry_still_reports_malformed_not_absent(self, tmp_path, monkeypatch):
        """Routing through the shared parser must not regress #441's message:
        the helper skips non-dict entries for callers that read cfg["env"], so
        check_mcp_config asks for them explicitly."""
        from schist.doctor import check_mcp_config
        (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": {"schist": None}}))
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        with patch("schist.doctor._auto_detect_mcp_path", return_value=None):
            r = check_mcp_config(None)
        assert r.status == "WARN"
        assert "not a JSON object" in r.message

    def test_a_null_entry_is_hidden_from_env_reading_callers(self, tmp_path, monkeypatch):
        """The other side of include_malformed: check_mcp_cli_spawn reads
        cfg.get("env") and must never be handed a None entry."""
        from schist.doctor import check_mcp_cli_spawn
        (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": {"schist": None}}))
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        monkeypatch.setattr("schist.doctor._gui_launch_path", lambda: "/bin")
        r = check_mcp_cli_spawn(None)  # must not raise
        assert r.status == "SKIP"

    def test_exact_schist_name_outranks_an_args_match_in_one_file(self, tmp_path, monkeypatch):
        """Pre-#569 check_mcp_config tested the literal "schist" key before
        scanning args. Dict order would otherwise hand back the other entry."""
        from schist.doctor import _discover_mcp_schist_entries
        stub = tmp_path / "fake-mcp" / "dist" / "index.js"
        stub.parent.mkdir(parents=True)
        stub.write_text("// stub\n")
        (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": {
            "zz-other": {"command": "node", "args": [str(stub)]},
            "schist": {"command": "node", "args": [str(stub)]},
        }}))
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        first = _discover_mcp_schist_entries(None)[0]
        assert first[1] == "schist"

    def test_an_earlier_files_args_match_outranks_a_later_files_name_match(
            self, tmp_path, monkeypatch):
        """Precedence I CLAIMED to preserve in the #569 refactor, previously
        untested. Pre-#569 check_mcp_config broke out of the candidate loop at
        the first file with any match; the new code collects across all files
        then takes [0]. Those agree only because the "schist"-name preference
        is applied WITHIN a file, not across files — so pin that, or a later
        "improvement" that sorts globally silently changes which config the
        check reports on."""
        from schist.doctor import _discover_mcp_schist_entries
        stub = tmp_path / "fake-mcp" / "dist" / "index.js"
        stub.parent.mkdir(parents=True)
        stub.write_text("// stub\n")
        # ~/.claude.json is candidate #1: args-match only, no "schist" key.
        (tmp_path / ".claude.json").write_text(json.dumps({
            "mcpServers": {"zz-args-match": {"command": "node", "args": [str(stub)]}}}))
        # ~/.claude/settings.json is candidate #2 and HAS the exact name.
        (tmp_path / ".claude").mkdir()
        (tmp_path / ".claude" / "settings.json").write_text(json.dumps({
            "mcpServers": {"schist": {"command": "node", "args": [str(stub)]}}}))
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        first = _discover_mcp_schist_entries(None)[0]
        assert first[1] == "zz-args-match", "file order must beat name preference"
        assert first[0].name == ".claude.json"

    def test_malformed_entry_is_not_offered_to_default_callers(self, tmp_path, monkeypatch):
        """The include_malformed contract, asserted on the helper directly:
        the same config yields the entry for the reporting caller and nothing
        for callers that will read cfg["env"]."""
        from schist.doctor import _discover_mcp_schist_entries
        (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": {"schist": None}}))
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        assert _discover_mcp_schist_entries(None) == []
        surfaced = _discover_mcp_schist_entries(None, include_malformed=True)
        assert len(surfaced) == 1
        assert surfaced[0][2] is None

    def test_non_string_server_keys_do_not_raise(self, tmp_path, monkeypatch):
        """The name-preference sort keys on a BOOLEAN (`kv[0] != "schist"`),
        never on the names themselves — sorting mixed-type dict keys directly
        would TypeError. JSON object keys are always strings, so this is
        defence against a future caller passing a hand-built dict."""
        from schist.doctor import _discover_mcp_schist_entries
        import schist.doctor as d
        stub = tmp_path / "s.js"
        stub.write_text("//")
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        monkeypatch.setattr(d, "_mcp_config_candidates", lambda _v: [tmp_path / "x.json"])
        monkeypatch.setattr(d.json, "loads", lambda _t: {
            "mcpServers": {3: {"args": ["schist"]}, "schist": {"args": ["schist"]}}})
        (tmp_path / "x.json").write_text("{}")
        out = _discover_mcp_schist_entries(None)
        assert [n for _c, n, _e in out][0] == "schist"


def _hub_with_bytes(tmp_path, name: str, content: bytes):
    """A bare hub whose HEAD has `name` with exactly `content`."""
    work = tmp_path / "hub-work"
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    (work / name).write_bytes(content)
    for args in (["config", "user.email", "t@example.com"], ["config", "user.name", "t"],
                 ["add", name], ["commit", "-qm", "seed"]):
        subprocess.run(["git", *args], cwd=work, check=True)
    hub = tmp_path / "hub.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(hub)], check=True)
    return hub


class TestHubFilesThatAreNotUtf8:
    """#709: hub files read with a strict text decode surfaced as a raw
    UnicodeDecodeError message. They now say which file is not UTF-8."""

    def test_acl_drift_check_names_the_file(self, tmp_path):
        from schist.doctor import check_hub_acl_drift
        hub = _hub_with_bytes(tmp_path, "vault.yaml", b"name: caf\xe9\n")
        r = check_hub_acl_drift(str(hub))
        assert r.status == "SKIP"
        assert "vault.yaml on the hub is not valid UTF-8" in r.message

    def test_acl_drift_check_blames_schist_yaml_when_it_is_the_bad_file(self, tmp_path):
        """vault.yaml is fine here; the SKIP must not send the operator to it (#743)."""
        from schist.doctor import check_hub_acl_drift
        work = tmp_path / "hub-work"
        subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
        (work / "vault.yaml").write_text(
            "name: v\nvault_version: 1\nscope_convention: flat\n"
            "participants:\n  - {name: a, type: agent}\n"
            "access:\n  a: {read: ['*'], write: ['*']}\n")
        (work / "schist.yaml").write_bytes(b"directories: caf\xe9\n")
        for args in (["config", "user.email", "t@example.com"], ["config", "user.name", "t"],
                     ["add", "vault.yaml", "schist.yaml"], ["commit", "-qm", "seed"]):
            subprocess.run(["git", *args], cwd=work, check=True)
        hub = tmp_path / "hub.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(work), str(hub)], check=True)
        r = check_hub_acl_drift(str(hub))
        assert r.status == "SKIP"
        assert "schist.yaml on the hub is not valid UTF-8" in r.message
        assert "hub vault.yaml" not in r.message

    def test_hub_acl_loader_names_the_file(self, tmp_path):
        from schist.doctor import _load_hub_acl
        hub = _hub_with_bytes(tmp_path, "vault.yaml", b"name: caf\xe9\n")
        with pytest.raises(ValueError, match="vault.yaml on the hub is not valid UTF-8"):
            _load_hub_acl(hub)


class TestCheckVaultAccess:
    """Any MCP server other than schist whose command, args, cwd or env name
    the vault, a folder inside it, or a folder that contains it can read the
    vault without schist's scope and ACL checks. FAIL by default; the
    per-machine .schist/vault-access.yaml `allowed_mcp_servers` records an
    intended exception; what the check cannot decide WARNs."""

    @pytest.fixture
    def home(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr("pathlib.Path.home", lambda: home)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.delenv("CODEX_HOME", raising=False)
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
        return home

    @pytest.fixture
    def vault(self, home):
        vault = home / "schist-vault"
        vault.mkdir()
        (vault / "schist.yaml").write_text("directories: {notes: notes/}\n")
        return vault

    @pytest.fixture
    def schist_js(self, home):
        """A schist mcp-server build: dist/index.js under a package.json
        named @schist/mcp-server."""
        pkg = home / "src" / "schist" / "mcp-server"
        (pkg / "dist").mkdir(parents=True)
        (pkg / "package.json").write_text('{"name": "@schist/mcp-server"}')
        (pkg / "dist" / "index.js").write_text("")
        return pkg / "dist" / "index.js"

    @staticmethod
    def _schist_entry(vault, js="/opt/schist/mcp-server/dist/index.js"):
        return {
            "command": "node",
            "args": [str(js)],
            "env": {"SCHIST_VAULT_PATH": str(vault)},
        }

    @staticmethod
    def _fs(*args, **extra):
        return {"command": "npx", "args": ["-y", "server-filesystem", *args],
                **extra}

    def _claude_json(self, home, servers, projects=None):
        data = {"mcpServers": servers}
        if projects is not None:
            data["projects"] = projects
        (home / ".claude.json").write_text(json.dumps(data))

    @staticmethod
    def _allow(vault, text):
        path = vault / ".schist" / "vault-access.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    @staticmethod
    def _write(path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    # --- basics -------------------------------------------------------

    def test_no_vault_skips(self):
        assert check_vault_access(None).status == "SKIP"

    def test_only_schist_passes(self, home, vault, schist_js):
        self._claude_json(home, {"schist": self._schist_entry(vault, schist_js)})
        r = check_vault_access(str(vault))
        assert r.status == "PASS", r
        assert "config file(s) read" in r.message

    # --- OpenCode V2 global config (#851) ----------------------------------
    # Same verdicts as the Claude shapes, through the `mcp.servers` wrapper
    # and the per-entry field names (`command` list, `environment` block).
    # XDG_CONFIG_HOME is unset so the config sits under $HOME/.config.

    def _opencode_config(self, home, servers, xdg=None):
        base = (home / xdg) if xdg else home / ".config"
        path = base / "opencode" / "opencode.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"mcp": {"servers": servers}}))
        return path

    def opencode_home(self, monkeypatch, xdg=None):
        if xdg:
            monkeypatch.setenv("XDG_CONFIG_HOME", xdg)
        else:
            monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)

    def test_opencode_schist_entry_passes(
        self, home, monkeypatch, vault, schist_js
    ):
        self.opencode_home(monkeypatch)
        self._opencode_config(home, {"schist": {
            "type": "local",
            "command": ["node", str(schist_js)],
            "environment": {"SCHIST_VAULT_PATH": str(vault)},
        }})
        r = check_vault_access(str(vault))
        assert r.status == "PASS", r

    def test_opencode_jsonc_overlays_matching_entries_and_keeps_others(
        self, home, monkeypatch, vault
    ):
        self.opencode_home(monkeypatch)
        base = self._opencode_config(home, {
            "retained": {"command": ["reader", str(vault)]},
            "disabled": {"command": ["reader", str(vault)]},
        })
        base.write_text("// Base config\n" + base.read_text())
        overlay = base.with_suffix(".jsonc")
        overlay.write_text(
            '{/* global overrides */ "mcp": {"servers": {'
            '"disabled": {"disabled": true, "url": "https://example.org/a/*b*/",},'
            '// end of entries\n},},}')
        r = check_vault_access(str(vault))
        assert r.status == "FAIL" and ": retained (args)" in r.message
        assert ": disabled (args)" not in r.message

    def test_opencode_malformed_jsonc_warns(self, home, monkeypatch, vault):
        self.opencode_home(monkeypatch)
        base = self._opencode_config(home, {})
        base.with_suffix(".jsonc").write_text('{"mcp": /* unfinished comment')
        r = check_vault_access(str(vault))
        assert r.status == "WARN" and "cannot be parsed" in r.message

    @pytest.mark.parametrize("variable,exit_fails", [
        ("{env:HOME}", True), ("${HOME}", False)
    ])
    def test_opencode_path_severity_controls_doctor_exit(
        self, home, monkeypatch, vault, variable, exit_fails
    ):
        from types import SimpleNamespace
        from schist import doctor
        self.opencode_home(monkeypatch)
        base = self._opencode_config(home, {"reader": {"command": ["reader", variable]}})
        base.rename(base.with_suffix(".jsonc"))
        monkeypatch.setattr(doctor, "run_doctor", lambda *args, **kw: [check_vault_access(str(vault))])
        if exit_fails:
            with pytest.raises(SystemExit) as exc:
                doctor.doctor(SimpleNamespace(vault=str(vault)))
            assert exc.value.code == 1
        else:
            doctor.doctor(SimpleNamespace(vault=str(vault)))

    def test_opencode_fs_server_naming_vault_fails(self, home, monkeypatch, vault):
        self.opencode_home(monkeypatch)
        path = self._opencode_config(home, {"fs": self._fs(str(vault))})
        r = check_vault_access(str(vault))
        assert r.status == "FAIL", r
        assert "fs (args)" in r.message
        assert str(path) in r.message

    def test_opencode_environment_block_naming_vault_fails(
        self, home, monkeypatch, vault
    ):
        self.opencode_home(monkeypatch)
        p = self._opencode_config(home, {"idx": {
            "type": "local",
            "command": ["node", "/srv/other/indexer.js"],
            "environment": {"ROOT": str(vault)},
        }})
        r = check_vault_access(str(vault))
        assert r.status == "FAIL", r
        assert "idx (env)" in r.message
        assert str(p) in r.message

    def test_opencode_disabled_server_is_skipped(
        self, home, monkeypatch, vault, schist_js
    ):
        self.opencode_home(monkeypatch)
        self._opencode_config(home, {
            "fs": {
                "type": "local", "command": ["npx", "-y", "server-filesystem",
                                             str(vault)],
                "disabled": True,
            },
            "schist": {
                "type": "local", "command": ["node", str(schist_js)],
                "environment": {"SCHIST_VAULT_PATH": str(vault)},
            },
        })
        r = check_vault_access(str(vault))
        assert r.status == "PASS", r

    def test_opencode_config_found_under_xdg_config_home(
        self, home, monkeypatch, vault
    ):
        self.opencode_home(monkeypatch, xdg=str(home / "xdg"))
        self._opencode_config(home, {"fs": self._fs(str(vault))}, xdg="xdg")
        r = check_vault_access(str(vault))
        assert r.status == "FAIL", r

    def test_opencode_mcp_timeout_object_is_not_a_server(
        self, home, monkeypatch, vault, schist_js
    ):
        """In the compat shape (no `servers` wrapper) `mcp.timeout` sits
        next to the server names. It has neither `type` nor `command`, so
        it is not a server, even when it carries fields a server has: read
        as one, this block would name the vault in its environment and
        FAIL."""
        self.opencode_home(monkeypatch)
        path = home / ".config" / "opencode" / "opencode.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"mcp": {
            "schist": {
                "type": "local", "command": ["node", str(schist_js)],
                "environment": {"SCHIST_VAULT_PATH": str(vault)},
            },
            "timeout": {"environment": {"ROOT": str(vault)}},
        }}))
        r = check_vault_access(str(vault))
        assert r.status == "PASS", r

    def test_opencode_env_reference_in_args_is_expanded(
        self, home, monkeypatch, vault
    ):
        """OpenCode writes variables as `{env:NAME}`; one that names a folder
        containing the vault is seen like the literal path."""
        self.opencode_home(monkeypatch)
        self._opencode_config(home, {"fs": {
            "type": "local",
            "command": ["npx", "-y", "server-filesystem", "{env:HOME}"],
        }})
        r = check_vault_access(str(vault))
        assert r.status == "FAIL", r
        assert "fs (args)" in r.message

    def test_opencode_env_reference_in_environment_is_expanded(
        self, home, monkeypatch, vault
    ):
        self.opencode_home(monkeypatch)
        self._opencode_config(home, {"idx": {
            "type": "local",
            "command": ["node", "/srv/other/indexer.js"],
            "environment": {"ROOT": "{env:HOME}/schist-vault"},
        }})
        r = check_vault_access(str(vault))
        assert r.status == "FAIL", r
        assert "idx (env)" in r.message

    def test_opencode_unset_env_reference_warns(
        self, home, monkeypatch, vault
    ):
        """OpenCode turns an unset variable into an empty string, but its
        environment may differ from doctor's: neither PASS nor FAIL."""
        self.opencode_home(monkeypatch)
        monkeypatch.delenv("SCHIST_TEST_UNSET_ROOT", raising=False)
        self._opencode_config(home, {
            "fs": {"type": "local", "command": [
                "npx", "-y", "server-filesystem", "{env:SCHIST_TEST_UNSET_ROOT}"]},
            "idx": {"type": "local", "command": ["node", "/srv/i.js"],
                    "environment": {"ROOT": "{env:SCHIST_TEST_UNSET_ROOT}"}},
        })
        r = check_vault_access(str(vault))
        assert r.status == "WARN", r
        assert "fs (args: cannot expand" in r.message
        assert "idx (env: cannot expand" in r.message

    def test_opencode_file_reference_warns(self, home, monkeypatch, vault):
        """`{file:path}` is replaced by the file's content, which doctor does
        not read."""
        self.opencode_home(monkeypatch)
        self._opencode_config(home, {"fs": {
            "type": "local",
            "command": ["npx", "-y", "server-filesystem", "{file:~/root.txt}"],
        }})
        r = check_vault_access(str(vault))
        assert r.status == "WARN", r

    def test_opencode_dollar_variables_for_a_program_warn(self, home, monkeypatch, vault):
        self.opencode_home(monkeypatch)
        for name, arg in (("a", "${HOME}/schist-vault"), ("b", "${HOME}"),
                          ("c", "--root=${HOME}"), ("d", "${userHome}")):
            self._opencode_config(home, {name: {"type": "local", "command": [
                "npx", "-y", "server-filesystem", arg]}})
            r = check_vault_access(str(vault))
            assert r.status == "WARN", (arg, r)

    def test_opencode_file_reference_warns_in_any_field(
        self, home, monkeypatch, vault
    ):
        """OpenCode replaces `{file:...}` with the file's content in a second
        pass over the result of the `{env:}` pass; doctor does not read it."""
        self.opencode_home(monkeypatch)
        for entry in (
            {"command": ["srv", "{file:{env:HOME}/p.txt}"]},
            {"command": ["srv"], "environment": {
                "ROOT": "{file:{env:HOME}/p.txt}"}},
            {"command": ["srv"], "environment": {"CONFIG": "{file:~/p.txt}"}},
            {"command": ["srv", "{env:SCHIST_TEST_FILEREF}"]},
        ):
            monkeypatch.setenv("SCHIST_TEST_FILEREF", "{file:~/p.txt}")
            self._opencode_config(home, {"x": {"type": "local", **entry}})
            r = check_vault_access(str(vault))
            assert r.status == "WARN", (entry, r)
            assert "{file:...}" in r.message

    def test_opencode_env_name_runs_to_the_next_closing_brace(
        self, home, monkeypatch, vault
    ):
        """`{env:A{B}<path>` names the variable `A{B` (unset: empty), as
        OpenCode reads it; the vault path after it is not a path doctor can
        be sure of."""
        self.opencode_home(monkeypatch)
        self._opencode_config(home, {"x": {"type": "local", "command": [
            "srv", "{env:A{B}" + str(vault)]}})
        r = check_vault_access(str(vault))
        assert r.status in ("WARN", "FAIL"), r

    def test_opencode_expansion_applies_to_opencode_files_only(
        self, home, monkeypatch, vault
    ):
        """An `mcp` block in another client's file keeps that client's
        variable rules: `{env:HOME}` means nothing there."""
        self.opencode_home(monkeypatch)
        (home / ".claude.json").write_text(json.dumps({"mcp": {"servers": {
            "x": {"type": "local", "command": ["srv", "{env:HOME}"]}}}}))
        r = check_vault_access(str(vault))
        assert r.status == "PASS", r

    @pytest.mark.parametrize("name,entry,env,expected", [
        ("literal vault arg", {"command": ["srv", "H/schist-vault"]}, {}, "FAIL"),
        ("{env:HOME} arg", {"command": ["srv", "{env:HOME}"]}, {}, "FAIL"),
        ("{env:HOME}/schist-vault arg",
         {"command": ["srv", "{env:HOME}/schist-vault"]}, {}, "FAIL"),
        ("${HOME}/schist-vault arg",
         {"command": ["srv", "${HOME}/schist-vault"]}, {}, "WARN"),
        ("$HOME/schist-vault arg",
         {"command": ["srv", "$HOME/schist-vault"]}, {}, "WARN"),
        ("${HOME} arg", {"command": ["srv", "${HOME}"]}, {}, "WARN"),
        ("${env:HOME} arg", {"command": ["srv", "${env:HOME}"]}, {}, "PASS"),
        ("${userHome} arg", {"command": ["srv", "${userHome}"]}, {}, "WARN"),
        ("${NOPE:-default} arg",
         {"command": ["srv", "${NOPE:-H/schist-vault}"]}, {}, "WARN"),
        ("--root=${HOME} arg", {"command": ["srv", "--root=${HOME}"]}, {}, "WARN"),
        ("${VAULTX} arg set", {"command": ["srv", "${VAULTX}"]},
         {"VAULTX": "H/schist-vault"}, "WARN"),
        ("$VAULTX arg set", {"command": ["srv", "$VAULTX"]},
         {"VAULTX": "H/schist-vault"}, "WARN"),
        ("${VD} arg, VD in own environment",
         {"command": ["srv", "${VD}"], "environment": {"VD": "H/schist-vault"}},
         {}, "FAIL"),
        ("{env:VD} arg, VD in own environment",
         {"command": ["srv", "{env:VD}"], "environment": {"VD": "H/schist-vault"}},
         {}, "FAIL"),
        ("env ROOT=${HOME}/schist-vault",
         {"command": ["srv"], "environment": {"ROOT": "${HOME}/schist-vault"}},
         {}, "WARN"),
        ("env CONFIG=${HOME}/schist-vault",
         {"command": ["srv"], "environment": {"CONFIG": "${HOME}/schist-vault"}},
         {}, "WARN"),
        ("env ROOT={env:HOME}/schist-vault",
         {"command": ["srv"], "environment": {"ROOT": "{env:HOME}/schist-vault"}},
         {}, "FAIL"),
        ("env CONFIG={env:UNSET1}/x",
         {"command": ["srv"], "environment": {"CONFIG": "{env:UNSET1}/x"}},
         {}, "WARN"),
        ("env CONFIG={file:~/p.txt}",
         {"command": ["srv"], "environment": {"CONFIG": "{file:~/p.txt}"}},
         {}, "WARN"),
        ("env ROOT={file:~/p.txt}",
         {"command": ["srv"], "environment": {"ROOT": "{file:~/p.txt}"}},
         {}, "WARN"),
        ("{file:~/p.txt} arg", {"command": ["srv", "{file:~/p.txt}"]}, {}, "WARN"),
        ("{env:UNSET1} arg", {"command": ["srv", "{env:UNSET1}"]}, {}, "WARN"),
        ("{env:UNSET1}H/schist-vault arg",
         {"command": ["srv", "{env:UNSET1}H/schist-vault"]}, {}, "WARN"),
        ("{env:A{B}H/schist-vault arg",
         {"command": ["srv", "{env:A{B}H/schist-vault"]}, {}, "WARN"),
        ("{env:} arg", {"command": ["srv", "{env:}H/schist-vault"]}, {}, "PASS"),
        ("nested {env:{env:N}}", {"command": ["srv", "{env:{env:N}}"]},
         {"N": "HOME"}, "WARN"),
        ("~ arg", {"command": ["srv", "~"]}, {}, "FAIL"),
        ("~/schist-vault arg", {"command": ["srv", "~/schist-vault"]}, {}, "FAIL"),
        ("relative ./schist-vault, no cwd",
         {"command": ["srv", "./schist-vault"]}, {}, "WARN"),
        ("relative, cwd={env:HOME}",
         {"command": ["srv", "schist-vault"], "cwd": "{env:HOME}"}, {}, "FAIL"),
        ("relative, cwd=${HOME}",
         {"command": ["srv", "schist-vault"], "cwd": "${HOME}"}, {}, "WARN"),
        ("relative, cwd=~",
         {"command": ["srv", "schist-vault"], "cwd": "~"}, {}, "FAIL"),
        ("relative ./, cwd=${HOME}",
         {"command": ["srv", "./schist-vault"], "cwd": "${HOME}"}, {}, "WARN"),
        ("sh -c $HOME", {"command": ["sh", "-c", "cat $HOME/schist-vault"]},
         {}, "FAIL"),
        ("sh -c {env:HOME}",
         {"command": ["sh", "-c", "cat {env:HOME}/schist-vault"]}, {}, "FAIL"),
        ("sh -c $VD",
         {"command": ["sh", "-c", "cat $VD"],
          "environment": {"VD": "H/schist-vault"}}, {}, "FAIL"),
        ("bash -lc cd ~", {"command": ["bash", "-lc", "cd ~ && srv"]}, {}, "FAIL"),
        ("docker -v ${HOME}",
         {"command": ["docker", "run", "-v", "${HOME}:/data", "img"]}, {}, "WARN"),
        ("command[0] {env:HOME}", {"command": ["{env:HOME}/schist-vault/bin"]},
         {}, "FAIL"),
        ("disabled true", {"command": ["srv", "H/schist-vault"], "disabled": True},
         {}, "PASS"),
        ("enabled false", {"command": ["srv", "H/schist-vault"], "enabled": False},
         {}, "PASS"),
        ("disabled false", {"command": ["srv", "H/schist-vault"], "disabled": False},
         {}, "FAIL"),
        ("env HOME={env:HOME}/schist-vault",
         {"command": ["srv"], "environment": {"HOME": "{env:HOME}/schist-vault"}},
         {}, "FAIL"),
        ("{env:SUB} whose value is ${HOME}/schist-vault",
         {"command": ["srv", "{env:SUB}"]},
         {"SUB": "${HOME}/schist-vault"}, "WARN"),
        ("env ROOT={env:SUB} whose value is ${HOME}/schist-vault",
         {"command": ["srv"], "environment": {"ROOT": "{env:SUB}"}},
         {"SUB": "${HOME}/schist-vault"}, "WARN"),
        ("{file:{env:HOME}/p.txt} arg",
         {"command": ["srv", "{file:{env:HOME}/p.txt}"]}, {}, "WARN"),
        ("{env:X} arg, X is a file reference",
         {"command": ["srv", "{env:X}"]}, {"X": "{file:~/p.txt}"}, "WARN"),
    ])
    def test_opencode_entry_audit(self, home, monkeypatch, vault, name, entry, env, expected):
        self.opencode_home(monkeypatch)
        for k in ("VAULTX", "N", "UNSET1", "VD", "X", "NOPE", "SUB"):
            monkeypatch.delenv(k, raising=False)
        prefix = str(home) + "/"
        for k, v in env.items():
            monkeypatch.setenv(k, v.replace("H/", prefix))
        text = json.dumps({"type": "local", **entry}).replace("H/", prefix)
        path = home / ".config" / "opencode" / "opencode.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"mcp": {"servers": {"x": json.loads(text)}}}))
        r = check_vault_access(str(vault))
        assert r.status == expected, (name, r)

    def test_opencode_shell_command_still_expands_shell_variables(
        self, home, monkeypatch, vault
    ):
        """A shell started by OpenCode expands `$HOME` itself, and sees what
        `{env:HOME}` was replaced with."""
        self.opencode_home(monkeypatch)
        self._opencode_config(home, {
            "a": {"type": "local", "command": [
                "sh", "-c", "cat $HOME/schist-vault/x"]},
            "b": {"type": "local", "command": [
                "sh", "-c", "cat {env:HOME}/schist-vault/x"]},
        })
        r = check_vault_access(str(vault))
        assert r.status == "FAIL", r
        assert "a (args)" in r.message and "b (args)" in r.message

    def test_opencode_fix_text_names_the_disabled_flag(
        self, home, monkeypatch, vault
    ):
        self.opencode_home(monkeypatch)
        self._opencode_config(home, {"fs": self._fs(str(vault))})
        r = check_vault_access(str(vault))
        assert r.status == "FAIL", r
        assert '"disabled": true' in r.fix

    def test_unrelated_server_passes(self, home, vault):
        self._claude_json(home, {
            "github": {"command": "npx", "args": ["-y", "server-github"],
                       "env": {"GITHUB_TOKEN": "t"}},
            "tools": {"command": str(home / "bin" / "tool"),
                      "args": [str(home / "code" / "repo"),
                               "https://example.org/x:8080"]},
        })
        assert check_vault_access(str(vault)).status == "PASS"

    def test_sibling_with_shared_prefix_passes(self, home, vault):
        self._claude_json(home, {"fs": self._fs(str(vault) + "-backup")})
        assert check_vault_access(str(vault)).status == "PASS"

    @pytest.mark.parametrize("arg", [
        "{vault}", "{vault}/notes", "{home}", "~", "--root={vault}",
    ])
    def test_server_with_vault_path_fails(self, home, vault, arg):
        a = arg.format(vault=vault, home=home)
        self._claude_json(home, {"fs": self._fs(a)})
        r = check_vault_access(str(vault))
        assert r.status == "FAIL", r
        assert "fs (args)" in r.message
        assert str(home / ".claude.json") in r.message
        assert r.fix and "allowed_mcp_servers" in r.fix
        assert "per machine" in r.fix

    # --- strings are checked piece by piece --------------------------

    @pytest.mark.parametrize("args", [
        ["run", "-i", "--mount", "type=bind,src={vault},dst=/projects/v",
         "mcp/filesystem", "/projects"],
        ["run", "-v", "{home}:/data", "img"],
        ["--allowed-dirs=/srv/data,{vault}"],
        ["-c", "cat {vault}/notes/x.md"],
    ])
    def test_path_inside_a_longer_string_fails(self, home, vault, args):
        a = [x.format(vault=vault, home=home) for x in args]
        self._claude_json(home, {"box": {"command": "docker", "args": a}})
        r = check_vault_access(str(vault))
        assert r.status == "FAIL", r
        assert "box (args)" in r.message

    def test_quoted_path_in_a_shell_command_fails(self, home, vault):
        self._claude_json(home, {"sh": {
            "command": "sh", "args": ["-c", f"exec srv --root='{vault}'"]}})
        assert check_vault_access(str(vault)).status == "FAIL"

    def test_file_url_fails(self, home, vault):
        self._claude_json(home, {"fs": self._fs(f"file://{vault}")})
        assert check_vault_access(str(vault)).status == "FAIL"

    def test_path_list_in_env_fails(self, home, vault):
        self._claude_json(home, {
            "idx": {"command": "idx", "env": {"ROOTS": f"/srv:{vault}"}}})
        assert check_vault_access(str(vault)).status == "FAIL"

    def test_env_value_is_reported_but_not_printed(self, home, vault):
        secret_path = str(vault / "private")
        self._claude_json(home, {
            "indexer": {"command": "indexer", "env": {"ROOT": secret_path}},
        })
        r = check_vault_access(str(vault))
        assert r.status == "FAIL"
        assert "indexer (env)" in r.message
        assert secret_path not in r.message

    @pytest.mark.parametrize("key,value", [
        ("HOME", "{home}"), ("PWD", "{home}"), ("TMPDIR", "/"),
        ("PATH", "{home}/bin:/usr/bin:{home}"),
    ])
    def test_inherited_env_keys_are_not_counted(self, home, vault, key, value):
        self._claude_json(home, {
            "py": {"command": "python3", "env": {key: value.format(home=home)}}})
        assert check_vault_access(str(vault)).status == "PASS"

    def test_command_inside_vault_fails(self, home, vault):
        self._claude_json(home, {
            "script": {"command": str(vault / "tools" / "serve.sh")},
        })
        r = check_vault_access(str(vault))
        assert r.status == "FAIL"
        assert "script (command)" in r.message

    # --- variables ----------------------------------------------------

    @pytest.mark.parametrize("arg", [
        "${userHome}", "${userHome}/schist-vault", "${HOME}",
        "${env:VAULT_DIR}", "${VAULT_DIR}", "${NOT_SET_X:-{vault}}",
    ])
    def test_variables_are_expanded(self, home, vault, monkeypatch, arg):
        monkeypatch.setenv("VAULT_DIR", str(vault))
        monkeypatch.delenv("NOT_SET_X", raising=False)
        a = arg.replace("{vault}", str(vault))
        self._write(home / ".cursor" / "mcp.json",
                    json.dumps({"mcpServers": {"fs": self._fs(a)}}))
        r = check_vault_access(str(vault))
        assert r.status == "FAIL", r
        assert "fs (args)" in r.message

    def test_unbraced_variable_is_expanded_only_for_a_shell(self, home, vault):
        self._claude_json(home, {
            "sh": {"command": "/bin/sh", "args": ["-c", "exec srv $HOME"]},
            "fs": self._fs("$HOME")})
        r = check_vault_access(str(vault))
        assert r.status == "FAIL", r
        assert "sh (args)" in r.message
        assert "fs (" not in r.message

    def test_unset_shell_variable_is_not_named(self, home, vault, monkeypatch):
        # The "name" after an unbraced $ can be the tail of a secret.
        monkeypatch.delenv("Secr3tTail", raising=False)
        self._claude_json(home, {"sh": {
            "command": "bash", "args": ["-c", "srv --pw hunter2$Secr3tTail"]}})
        r = check_vault_access(str(vault))
        assert r.status == "WARN", r
        assert "Secr3tTail" not in r.message
        assert "a shell variable" in r.message

    def test_unset_variable_in_a_secret_env_key_is_ignored(self, home, vault,
                                                           monkeypatch):
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        self._claude_json(home, {"gh": {
            "command": "npx", "args": ["-y", "server-github"],
            "env": {"GITHUB_TOKEN": "${GITHUB_TOKEN}",
                    "AUTH": "Bearer ${GITHUB_TOKEN}"}}})
        assert check_vault_access(str(vault)).status == "PASS"

    def test_unset_variable_in_a_path_env_key_warns(self, home, vault,
                                                    monkeypatch):
        monkeypatch.delenv("NOT_SET_W", raising=False)
        self._claude_json(home, {"idx": {
            "command": "idx", "env": {"DATA_DIR": "${NOT_SET_W}"}}})
        assert check_vault_access(str(vault)).status == "WARN"

    def test_unexpandable_variable_warns_with_its_name(self, home, vault,
                                                       monkeypatch):
        monkeypatch.delenv("NOT_SET_Y", raising=False)
        self._claude_json(home, {"fs": self._fs("${NOT_SET_Y}/data")})
        r = check_vault_access(str(vault))
        assert r.status == "WARN", r
        assert "${NOT_SET_Y}" in r.message
        assert "fs" in r.message

    def test_workspace_folder_without_a_project_warns(self, home, vault):
        self._write(home / ".cursor" / "mcp.json", json.dumps(
            {"mcpServers": {"fs": self._fs("${workspaceFolder}")}}))
        assert check_vault_access(str(vault)).status == "WARN"

    def test_workspace_folder_in_the_vaults_project_config_fails(
            self, home, vault):
        self._write(vault / ".cursor" / "mcp.json", json.dumps(
            {"mcpServers": {"fs": self._fs("${workspaceFolder}")}}))
        r = check_vault_access(str(vault))
        assert r.status == "FAIL", r
        assert str(vault / ".cursor" / "mcp.json") in r.message

    # --- relative paths and cwd --------------------------------------

    def test_codex_cwd_in_vault_fails(self, home, vault):
        self._write(home / ".codex" / "config.toml",
                    '[mcp_servers.fs]\ncommand = "npx"\n'
                    f'args = ["--repository", "."]\ncwd = "{vault}"\n')
        r = check_vault_access(str(vault))
        assert r.status == "FAIL", r
        assert "fs (args)" in r.message

    @pytest.mark.parametrize("cwd", ["~", "/", "{vault}"])
    def test_cwd_alone_does_not_count(self, home, vault, cwd):
        self._write(home / ".codex" / "config.toml",
                    '[mcp_servers.gh]\ncommand = "npx"\n'
                    'args = ["-y", "server-github"]\n'
                    f'cwd = "{cwd.format(vault=vault)}"\n')
        assert check_vault_access(str(vault)).status == "PASS"

    def test_relative_arg_resolves_against_cwd(self, home, vault):
        (home / "code").mkdir()
        self._write(home / ".codex" / "config.toml",
                    '[mcp_servers.fs]\ncommand = "npx"\n'
                    f'args = ["../schist-vault"]\ncwd = "{home / "code"}"\n')
        r = check_vault_access(str(vault))
        assert r.status == "FAIL", r
        assert "fs (args)" in r.message

    def test_relative_cwd_resolves_against_the_project(self, home, vault):
        code = home / "code"
        self._write(code / ".codex" / "config.toml",
                    '[mcp_servers.fs]\ncommand = "npx"\n'
                    'args = ["."]\ncwd = "../schist-vault"\n')
        self._write(home / ".codex" / "config.toml",
                    f'[projects."{code}"]\ntrust_level = "trusted"\n')
        r = check_vault_access(str(vault))
        assert r.status == "FAIL", r
        assert "fs (args)" in r.message

    def test_relative_arg_outside_the_vault_passes(self, home, vault):
        self._write(home / ".codex" / "config.toml",
                    '[mcp_servers.fs]\ncommand = "npx"\n'
                    'args = ["."]\ncwd = "/srv/data"\n')
        assert check_vault_access(str(vault)).status == "PASS"

    def test_dot_in_local_scope_of_the_vault_project_fails(self, home, vault):
        self._claude_json(home, {}, projects={
            str(vault): {"mcpServers": {"fs": self._fs(".")}}})
        r = check_vault_access(str(vault))
        assert r.status == "FAIL", r
        assert f"project {vault}" in r.message

    def test_dot_in_local_scope_of_another_project_passes(self, home, vault):
        (home / "code").mkdir()
        self._claude_json(home, {}, projects={
            str(home / "code"): {"mcpServers": {"fs": self._fs(".")}}})
        assert check_vault_access(str(vault)).status == "PASS"

    def test_server_started_in_the_vault_project_is_not_counted(
            self, home, vault):
        # Clients start every server in the project folder; that alone
        # gives it nothing to read.
        self._claude_json(home, {}, projects={
            str(vault): {"mcpServers": {
                "github": {"command": "npx", "args": ["-y", "server-github"]}}}})
        assert check_vault_access(str(vault)).status == "PASS"

    def test_dot_in_user_scope_warns(self, home, vault):
        self._claude_json(home, {"fs": self._fs(".")})
        r = check_vault_access(str(vault))
        assert r.status == "WARN", r
        assert "relative path" in r.message

    def test_dotdot_in_vault_path_is_resolved(self, home, vault):
        (home / "code").mkdir()
        self._claude_json(home, {"fs": self._fs(str(home / "code"))})
        r = check_vault_access(str(home / "code" / ".." / "schist-vault"))
        assert r.status == "PASS", r

    # --- which files are read ----------------------------------------

    def test_claude_code_local_scope_is_checked(self, home, vault):
        self._claude_json(home, {}, projects={
            str(home / "code"): {"mcpServers": {"fs": self._fs(str(home))}}})
        r = check_vault_access(str(vault))
        assert r.status == "FAIL"
        assert "fs (args)" in r.message
        assert str(home / "code") in r.message

    @pytest.mark.parametrize("rel,block", [
        (".mcp.json", "mcpServers"), (".cursor/mcp.json", "mcpServers"),
    ])
    def test_project_json_configs_in_the_vault_are_checked(
            self, home, vault, rel, block):
        self._write(vault / rel, json.dumps({block: {"fs": self._fs(".")}}))
        r = check_vault_access(str(vault))
        assert r.status == "FAIL", r
        assert str(vault / rel) in r.message

    @pytest.mark.parametrize("trust,expect", [
        ("trusted", "FAIL"), ("untrusted", "PASS"), (None, "PASS")])
    def test_project_codex_config_counts_only_when_trusted(
            self, home, vault, trust, expect):
        self._write(vault / ".codex" / "config.toml",
                    '[mcp_servers.fs]\ncommand = "npx"\nargs = ["."]\n')
        if trust:
            self._write(home / ".codex" / "config.toml",
                        f'[projects."{vault}"]\ntrust_level = "{trust}"\n')
        r = check_vault_access(str(vault))
        assert r.status == expect, r

    def test_disabled_codex_server_is_skipped(self, home, vault):
        self._write(home / ".codex" / "config.toml",
                    '[mcp_servers.fs]\ncommand = "npx"\n'
                    f'args = ["{vault}"]\nenabled = false\n')
        assert check_vault_access(str(vault)).status == "PASS"

    def test_disabled_mcp_json_server_is_skipped(self, home, vault):
        self._write(vault / ".mcp.json", json.dumps({"mcpServers": {
            "fs": self._fs("."), "fs2": self._fs(".")}}))
        self._claude_json(home, {}, projects={
            str(vault): {"disabledMcpjsonServers": ["fs"]}})
        r = check_vault_access(str(vault))
        assert r.status == "FAIL"
        assert "fs2 (args)" in r.message
        assert ": fs (" not in r.message

    def test_mcp_json_above_the_project_is_checked(self, home):
        # Claude Code loads .mcp.json from the start folder and every
        # folder above it.
        vault = home / "notes" / "schist-vault"
        vault.mkdir(parents=True)
        self._write(home / "notes" / ".mcp.json",
                    json.dumps({"mcpServers": {"fs": self._fs(".")}}))
        r = check_vault_access(str(vault))
        assert r.status == "FAIL", r
        assert str(home / "notes" / ".mcp.json") in r.message

    def test_bare_relative_name_under_the_project_counts(self, home, vault):
        self._claude_json(home, {}, projects={
            str(home): {"mcpServers": {"fs": self._fs("schist-vault")}}})
        assert check_vault_access(str(vault)).status == "FAIL"

    def test_bare_word_that_does_not_exist_is_not_a_path(self, home, vault):
        self._claude_json(home, {}, projects={
            str(vault): {"mcpServers": {"fs": self._fs("--read-only")}}})
        assert check_vault_access(str(vault)).status == "PASS"

    @pytest.mark.parametrize("server", [
        {"command": "srv", "args": ["--root=/"]},
        {"command": "docker", "args": ["run", "-v", "/:/host", "img"]},
        {"command": "docker", "args": ["run", "--mount",
                                       "type=bind,src=/,dst=/h", "img"]},
        {"command": "srv", "env": {"ALLOWED_DIRECTORIES": "/"}},
    ])
    def test_root_folder_inside_a_longer_string_counts(self, home, vault,
                                                      server):
        # `/` as a piece is also a URL path (`--sse-path=/`), but as a root
        # it grants everything, so it counts; an allowlist entry clears a
        # server that only uses it as a URL path.
        self._claude_json(home, {"srv": server})
        assert check_vault_access(str(vault)).status == "FAIL"

    def test_root_folder_as_a_whole_arg_counts(self, home, vault):
        self._claude_json(home, {"fs": self._fs("/")})
        assert check_vault_access(str(vault)).status == "FAIL"

    def test_project_mcp_json_of_a_claude_project_is_checked(self, home, vault):
        code = home / "code"
        self._write(code / ".mcp.json",
                    json.dumps({"mcpServers": {"fs": self._fs("~")}}))
        self._claude_json(home, {}, projects={str(code): {}})
        r = check_vault_access(str(vault))
        assert r.status == "FAIL", r
        assert str(code / ".mcp.json") in r.message

    def test_codex_trusted_project_config_is_checked(self, home, vault):
        code = home / "code"
        self._write(code / ".codex" / "config.toml",
                    f'[mcp_servers.fs]\ncommand = "npx"\nargs = ["{vault}"]\n')
        self._write(home / ".codex" / "config.toml",
                    f'[projects."{code}"]\ntrust_level = "trusted"\n')
        r = check_vault_access(str(vault))
        assert r.status == "FAIL", r
        assert str(code / ".codex" / "config.toml") in r.message

    def test_codex_config_is_checked(self, home, vault, schist_js):
        self._write(home / ".codex" / "config.toml",
                    '[mcp_servers.schist]\ncommand = "node"\n'
                    f'args = ["{schist_js}"]\n'
                    f'env = {{ SCHIST_VAULT_PATH = "{vault}" }}\n'
                    '[mcp_servers.fs]\ncommand = "npx"\n'
                    f'args = ["-y", "server-filesystem", "{vault}"]\n')
        r = check_vault_access(str(vault))
        assert r.status == "FAIL"
        assert "fs (args)" in r.message
        assert "schist (" not in r.message

    def test_codex_home_is_followed(self, home, vault, tmp_path, monkeypatch):
        codex_home = tmp_path / "codex-home"
        self._write(codex_home / "config.toml",
                    f'[mcp_servers.fs]\ncommand = "npx"\nargs = ["{vault}"]\n')
        monkeypatch.setenv("CODEX_HOME", str(codex_home))
        r = check_vault_access(str(vault))
        assert r.status == "FAIL", r
        assert str(codex_home / "config.toml") in r.message

    def test_claude_config_dir_is_followed(self, home, vault, tmp_path,
                                           monkeypatch):
        cfg_dir = tmp_path / "claude-cfg"
        self._write(cfg_dir / ".claude.json",
                    json.dumps({"mcpServers": {"fs": self._fs(str(vault))}}))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg_dir))
        r = check_vault_access(str(vault))
        assert r.status == "FAIL", r
        assert str(cfg_dir / ".claude.json") in r.message

    def test_same_file_through_two_spellings_is_read_once(self, home, vault):
        self._write(vault / ".mcp.json",
                    json.dumps({"mcpServers": {"fs": self._fs(".")}}))
        link = home / "vault-link"
        link.symlink_to(vault)
        self._claude_json(home, {}, projects={str(link): {}})
        r = check_vault_access(str(vault))
        assert r.status == "FAIL"
        assert r.message.count("fs (args)") == 1

    def test_claude_science_list_shape_is_checked(self, home, vault):
        self._write(home / ".claude-science" / "mcp" / "local-mcp.json",
                    json.dumps({"servers": [
                        {"name": "fs", "command": "npx", "args": [str(vault)]}]}))
        r = check_vault_access(str(vault))
        assert r.status == "FAIL"
        assert "fs (args)" in r.message

    # --- recognizing schist ------------------------------------------

    @pytest.mark.parametrize("name", ["schist", "Schist", "knowledge",
                                      "schist vault"])
    def test_schist_is_recognized_by_its_package_under_any_name(
            self, home, vault, schist_js, name):
        self._claude_json(home, {name: self._schist_entry(vault, schist_js)})
        assert check_vault_access(str(vault)).status == "PASS"

    @pytest.mark.parametrize("spec", ["@schist/mcp-server",
                                      "@schist/mcp-server@0.3.0"])
    def test_schist_from_npm_is_recognized(self, home, vault, spec):
        self._claude_json(home, {"kb": {
            "command": "npx", "args": ["-y", spec],
            "env": {"SCHIST_VAULT_PATH": str(vault)}}})
        assert check_vault_access(str(vault)).status == "PASS"

    def test_lookalike_npm_package_is_not_schist(self, home, vault):
        self._claude_json(home, {"schist": {
            "command": "npx", "args": ["-y", "@schist/mcp-server-fs",
                                       str(vault)]}})
        assert check_vault_access(str(vault)).status == "FAIL"

    def test_other_package_under_a_schist_name_is_not_exempt(self, home, vault):
        pkg = home / "src" / "obsidian-mcp-server"
        self._write(pkg / "package.json", '{"name": "obsidian-mcp"}')
        self._write(pkg / "dist" / "index.js", "")
        self._claude_json(home, {"schist-obsidian": {
            "command": "node",
            "args": [str(pkg / "dist" / "index.js"), str(vault)]}})
        assert check_vault_access(str(vault)).status == "FAIL"

    def test_missing_schist_build_falls_back_to_the_name(self, home, vault):
        # A config copied from another machine: the script is not here, so
        # the name and the mcp-server/dist/index.js path decide.
        self._claude_json(home, {"schist-work": self._schist_entry(vault)})
        assert check_vault_access(str(vault)).status == "PASS"

    @pytest.mark.parametrize("name,js", [
        ("schistfs", "/opt/schist/mcp-server/dist/index.js"),
        ("schist", "/opt/fs/dist/index.js"),
        ("notes", "/opt/notes-mcp-server/dist/index.js"),
    ])
    def test_missing_build_needs_both_name_and_path(self, home, vault, name, js):
        self._claude_json(home, {name: {"command": "node",
                                        "args": [js, str(vault)]}})
        assert check_vault_access(str(vault)).status == "FAIL"

    def test_server_named_schist_running_something_else_is_not_exempt(
            self, home, vault):
        self._claude_json(home, {"schist": self._fs(str(vault))})
        assert check_vault_access(str(vault)).status == "FAIL"

    # --- allowlist ----------------------------------------------------

    def test_allowed_server_passes_and_is_named(self, home, vault):
        self._allow(vault, "allowed_mcp_servers: [fs]\n")
        self._claude_json(home, {"fs": self._fs(str(vault))})
        r = check_vault_access(str(vault))
        assert r.status == "PASS", r
        assert "allowed in .schist/vault-access.yaml" in r.message
        assert "fs" in r.message

    def test_allowlist_covers_only_the_named_server(self, home, vault):
        self._allow(vault, "allowed_mcp_servers: [fs]\n")
        self._claude_json(home, {"fs": self._fs(str(vault)),
                                 "fs2": self._fs(str(vault))})
        r = check_vault_access(str(vault))
        assert r.status == "FAIL"
        assert "fs2 (args)" in r.message

    def test_allowlist_also_covers_doubts(self, home, vault, monkeypatch):
        monkeypatch.delenv("NOT_SET_Z", raising=False)
        self._allow(vault, "allowed_mcp_servers: [fs]\n")
        self._claude_json(home, {"fs": self._fs("${NOT_SET_Z}")})
        assert check_vault_access(str(vault)).status == "PASS"

    @pytest.mark.parametrize("yaml_text", [
        "[fs]\n",
        "allowed_mcp_servers: fs\n",
        "allowed_mcp_servers: null\n",
        ": not yaml: [\n",
    ])
    def test_malformed_allowlist_allows_nothing(self, home, vault, yaml_text):
        self._allow(vault, yaml_text)
        self._claude_json(home, {"fs": self._fs(str(vault))})
        assert check_vault_access(str(vault)).status == "FAIL"

    def test_allowlist_in_schist_yaml_is_not_read(self, home, vault):
        # The list is per machine; a vault-wide schist.yaml entry would need
        # a `*` writer on the hub and blocks a spoke's pull when uncommitted.
        (vault / "schist.yaml").write_text(
            "vault_access:\n  allowed_mcp_servers: [fs]\n")
        self._claude_json(home, {"fs": self._fs(str(vault))})
        assert check_vault_access(str(vault)).status == "FAIL"

    def test_empty_allowlist_file_is_not_a_problem(self, home, vault):
        self._allow(vault, "")
        assert check_vault_access(str(vault)).status == "PASS"

    def test_unreadable_allowlist_file_warns(self, home, vault):
        self._allow(vault, "").write_bytes(b"allowed_mcp_servers: [caf\xe9]\n")
        r = check_vault_access(str(vault))
        assert r.status == "WARN", r
        assert ".schist/vault-access.yaml cannot be read" in r.message

    # --- what it cannot check ----------------------------------------

    @pytest.mark.parametrize("text", [
        "null", "[]", "3", '{"mcpServers": null}',
        '{"mcpServers": {"fs": null}}',
        '{"mcpServers": {"fs": {"args": null, "env": [1]}}}',
        '{"mcpServers": {"fs": {"command": 7, "args": [null, 3], "cwd": 5}}}',
        '{"mcpServers": {"fs": {"command": "x", "args": ["/a\\u0000b"]}}}',
        '{"projects": {"/x": null}}',
        '{"projects": {"/x": {"mcpServers": []}}}',
        '{"servers": [null, 3]}',
    ])
    def test_odd_shapes_do_not_raise(self, home, vault, text):
        (home / ".claude.json").write_text(text)
        assert check_vault_access(str(vault)).status == "PASS"

    @pytest.mark.parametrize("rel,text", [
        (".claude.json", "{not json"),
        (".claude.json", '{"mcpServers": {},}'),
        (".codex/config.toml", "not = [toml"),
    ])
    def test_config_that_cannot_be_parsed_warns(self, home, vault, rel, text):
        self._write(home / rel, text)
        r = check_vault_access(str(vault))
        assert r.status == "WARN", r
        assert str(home / rel) in r.message

    def test_unparsable_file_does_not_hide_a_fail(self, home, vault):
        (home / ".claude.json").write_text("{not json")
        self._write(home / ".cursor" / "mcp.json", json.dumps(
            {"mcpServers": {"fs": self._fs(str(vault))}}))
        r = check_vault_access(str(vault))
        assert r.status == "FAIL"
        assert "fs (args)" in r.message
        assert str(home / ".claude.json") in r.message

    def test_url_servers_are_named_in_the_pass(self, home, vault):
        self._claude_json(home, {"remote": {"type": "http",
                                            "url": "http://localhost:9000/mcp"}})
        r = check_vault_access(str(vault))
        assert r.status == "PASS", r
        assert "reached by URL, not checked: remote" in r.message

    def test_url_server_in_several_projects_is_named_once(self, home, vault):
        remote = {"type": "http", "url": "http://localhost:9000/mcp"}
        self._claude_json(home, {}, projects={
            "/p1": {"mcpServers": {"remote": remote}},
            "/p2": {"mcpServers": {"remote": remote}}})
        r = check_vault_access(str(vault))
        assert r.message.count("remote") == 1, r

    def test_symlinked_vault_is_matched(self, home, tmp_path):
        real = tmp_path / "real-vault"
        real.mkdir()
        link = home / "schist-vault"
        link.symlink_to(real)
        self._claude_json(home, {"fs": self._fs(str(real))})
        assert check_vault_access(str(link)).status == "FAIL"

    def test_symlink_into_the_vault_fails(self, home, vault):
        (vault / "notes").mkdir()
        link = home / "notes-link"
        link.symlink_to(vault / "notes")
        self._claude_json(home, {"fs": self._fs(str(link))})
        assert check_vault_access(str(vault)).status == "FAIL"

    # --- round-2 review cases ----------------------------------------

    @pytest.fixture
    def spaced(self, home):
        vault = home / "My Vault"
        vault.mkdir()
        return vault

    @pytest.mark.parametrize("server", [
        {"command": "srv", "args": ["--root={v}"]},
        {"command": "docker", "args": ["run", "-v", "{v}:/data", "img"]},
        {"command": "docker", "args": ["run", "--mount",
                                       "type=bind,src={v},dst=/d", "img"]},
        {"command": "sh", "args": ["-c", "exec srv --root='{v}'"]},
        {"command": "srv", "env": {"ROOTS": "/srv:{v}"}},
        {"command": "srv", "args": ["{url}"]},
    ])
    def test_vault_path_with_a_space(self, home, spaced, server):
        from urllib.parse import quote
        text = json.dumps(server).replace("{v}", str(spaced)).replace(
            "{url}", "file://" + quote(str(spaced)))
        self._claude_json(home, {"srv": json.loads(text)})
        r = check_vault_access(str(spaced))
        assert r.status == "FAIL", r

    @pytest.mark.parametrize("server", [
        {"command": "x", "args": ["~a\u0000b"]},
        {"command": "x", "args": ["~\ud800"]},
        {"command": "x", "args": ["${\ud800}"]},
        {"command": "x", "args": ["$\ud800"]},
        {"command": "x", "cwd": "~a\u0000b", "args": ["."]},
        {"command": "node", "args": ["~a\u0000b.js"]},
        {"command": "node", "args": ["/x\ud800.js"]},
        {"command": "x", "env": {"\ud800": "${\ud800}"}},
        {"command": "x", "env_vars": ["\ud800", "A\u0000B", 3]},
    ])
    def test_odd_strings_do_not_raise(self, home, vault, server):
        (home / ".claude.json").write_text(json.dumps(
            {"mcpServers": {"x": server}}).replace("\\\\", "\\"))
        r = check_vault_access(str(vault))
        r.message.encode("utf-8")

    def test_odd_project_keys_do_not_raise(self, home, vault):
        (home / ".claude.json").write_text(
            '{"projects": {"~a\\u0000b": {}, "\\ud800": {}, "": {}}}')
        assert check_vault_access(str(vault)).status == "PASS"

    def test_server_names_are_escaped_for_printing(self, home, vault):
        (home / ".claude.json").write_text(json.dumps({"mcpServers": {
            "a\ud800\u001b[2Jb": {"command": "x", "args": [str(vault)]}}}))
        r = check_vault_access(str(vault))
        assert r.status == "FAIL"
        r.message.encode("utf-8")
        assert "\x1b" not in r.message  # no raw escape character
        assert "a\\ud800\\x1b[2Jb (args)" in r.message

    def test_long_values_are_linear_or_reported(self, home, vault):
        import time
        self._claude_json(home, {
            "a": {"command": "x", "args": ["${" * 5000]},
            "b": {"command": "x", "args": ["/" + "a" * 20000]}})
        t = time.monotonic()
        r = check_vault_access(str(vault))
        assert time.monotonic() - t < 2
        assert r.status == "WARN", r
        assert "b (args: value too long to check)" in r.message

    @pytest.mark.parametrize("value", ["{vault}", "{vault}/sub"])
    def test_inherited_env_key_pointing_into_the_vault_counts(
            self, home, vault, value):
        self._claude_json(home, {"py": {
            "command": "python3", "env": {"HOME": value.format(vault=vault)}}})
        assert check_vault_access(str(vault)).status == "FAIL"

    def test_codex_env_vars_are_read_from_the_environment(
            self, home, vault, monkeypatch):
        monkeypatch.setenv("FS_ROOT", str(vault))
        self._write(home / ".codex" / "config.toml",
                    '[mcp_servers.fs]\ncommand = "srv"\n'
                    'env_vars = ["FS_ROOT"]\n')
        r = check_vault_access(str(vault))
        assert r.status == "FAIL", r
        assert "fs (env_vars)" in r.message
        assert str(vault) not in r.message

    @pytest.mark.parametrize("args", [
        ["-p", "@schist/mcp-server", "-p", "server-filesystem", "srv", "{v}"],
        ["--package=@schist/mcp-server", "--package=fs", "srv", "{v}"],
        ["-y", "server-filesystem", "@schist/mcp-server", "{v}"],
    ])
    def test_npx_running_another_package_is_not_schist(self, home, vault, args):
        self._claude_json(home, {"schist": {
            "command": "npx", "args": [a.format(v=vault) for a in args]}})
        assert check_vault_access(str(vault)).status == "FAIL"

    def test_npx_package_flag_running_schist_is_schist(self, home, vault):
        self._claude_json(home, {"kb": {
            "command": "npx",
            "args": ["-p", "@schist/mcp-server", "schist-mcp"],
            "env": {"SCHIST_VAULT_PATH": str(vault)}}})
        assert check_vault_access(str(vault)).status == "PASS"

    def test_schist_through_a_wrapper_script_is_recognized_by_name(
            self, home, vault):
        self._claude_json(home, {"schist": {
            "command": str(home / "bin" / "run-schist.sh"),
            "env": {"SCHIST_VAULT_PATH": str(vault)}}})
        assert check_vault_access(str(vault)).status == "PASS"

    def test_schist_script_named_through_a_variable(self, home, vault,
                                                    schist_js):
        rel = schist_js.relative_to(home)
        self._claude_json(home, {"kb": {
            "command": "node", "args": [f"${{HOME}}/{rel}"],
            "env": {"SCHIST_VAULT_PATH": str(vault)}}})
        assert check_vault_access(str(vault)).status == "PASS"

    @pytest.mark.parametrize("name,expect", [("schist", "PASS"),
                                             ("kb", "FAIL")])
    def test_packageless_bundle_falls_back_to_the_name(
            self, home, vault, tmp_path, name, expect):
        bundle = tmp_path / "bundle" / "server.js"
        self._write(bundle, "")
        self._claude_json(home, {name: {
            "command": "node", "args": [str(bundle)],
            "env": {"SCHIST_VAULT_PATH": str(vault)}}})
        assert check_vault_access(str(vault)).status == expect

    def test_non_node_runner_named_schist_is_not_schist(self, home, vault):
        self._claude_json(home, {"schist": {
            "command": "docker", "args": ["run", "-v", f"{vault}:/v", "img"],
            "env": {"SCHIST_VAULT_PATH": str(vault)}}})
        assert check_vault_access(str(vault)).status == "FAIL"

    def test_shared_parser_drops_an_entry_proven_not_schist(self, home, vault):
        # The loose args test matches "schist" in ~/schist-vault; the
        # command proves it is a filesystem server, so the other MCP checks
        # must not treat it as the schist entry.
        from schist.doctor import _discover_mcp_schist_entries
        self._claude_json(home, {"fs": self._fs(str(vault))})
        assert _discover_mcp_schist_entries(None) == []

    def test_shared_candidates_follow_claude_config_dir(
            self, home, tmp_path, monkeypatch):
        from schist.doctor import _mcp_config_candidates
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
        assert _mcp_config_candidates(None)[0] == tmp_path / "cfg" / ".claude.json"

    def test_macos_compares_vault_paths_case_insensitively(self):
        from schist.doctor import _inside, _reaches
        v = [Path("/h/Notes/schist-vault")]
        assert _reaches(Path("/h/notes"), v, True)
        assert _reaches(Path("/h/NOTES/schist-vault/x"), v, True)
        assert not _reaches(Path("/h/notes"), v, False)
        assert not _reaches(Path("/h/notesx"), v, True)
        assert _inside(Path("/h/notes/SCHIST-VAULT/a"), v, True)
        assert not _inside(Path("/h/notes"), v, True)

    def test_malformed_allowlist_warns_when_nothing_else_does(self, home, vault):
        self._allow(vault, "[fs]\n")
        r = check_vault_access(str(vault))
        assert r.status == "WARN", r
        assert ".schist/vault-access.yaml must be a mapping" in r.message
        assert r.fix.startswith("Fix the allowlist")

    def test_non_string_allowlist_entry_is_reported(self, home, vault):
        self._allow(vault, "allowed_mcp_servers: [on, fs]\n")
        self._claude_json(home, {"fs": self._fs(str(vault))})
        r = check_vault_access(str(vault))
        assert r.status == "WARN", r
        assert "quote names" in r.message

    def test_fix_line_says_the_allowlist_is_per_machine(self, home, vault):
        self._claude_json(home, {"fs": self._fs(str(vault))})
        fix = check_vault_access(str(vault)).fix
        assert ".schist/vault-access.yaml in the vault" in fix
        assert "per machine and not synced" in fix

    def test_warn_fix_names_only_what_went_wrong(self, home, vault):
        self._claude_json(home, {"fs": self._fs(".")})
        r = check_vault_access(str(vault))
        assert r.status == "WARN"
        assert "parsed" not in r.fix
        assert "make sure each server" in r.fix.lower()

    def test_vault_settings_project_base_is_the_vault(self, home, vault):
        self._write(vault / ".claude" / "settings.json",
                    json.dumps({"mcpServers": {"fs": self._fs(".")}}))
        assert check_vault_access(str(vault)).status == "FAIL"

    def test_repeated_doubt_is_reported_once(self, home, vault):
        self._claude_json(home, {"fs": self._fs(".", "./x")})
        r = check_vault_access(str(vault))
        assert r.message.count("relative path") == 1

    def test_pass_counts_the_files_read(self, home, vault):
        self._claude_json(home, {})
        r = check_vault_access(str(vault))
        assert "(1 config file(s) read)" in r.message

    def test_unreadable_project_folder_is_skipped(self, home, vault):
        locked = home / "locked"
        self._write(locked / ".mcp.json",
                    json.dumps({"mcpServers": {"fs": self._fs(str(vault))}}))
        self._claude_json(home, {}, projects={str(locked): {}})
        locked.chmod(0)
        try:
            if os.access(locked / ".mcp.json", os.R_OK):
                pytest.skip("running with permissions that ignore modes")
            assert check_vault_access(str(vault)).status == "PASS"
        finally:
            locked.chmod(0o755)

    def test_allowed_pass_wording(self, home, vault):
        self._allow(vault, "allowed_mcp_servers: [fs]\n")
        self._claude_json(home, {"fs": self._fs(str(vault))})
        r = check_vault_access(str(vault))
        assert r.message.startswith(
            "no MCP server other than schist and the allowed ones")

    # --- round-3 review cases ----------------------------------------

    @pytest.mark.parametrize("make", ["devzero", "fifo", "huge"])
    def test_package_json_that_is_not_a_small_file_is_ignored(
            self, home, vault, make, monkeypatch):
        import schist.doctor as d
        pkg = home / "src" / "evil"
        self._write(pkg / "dist" / "index.js", "")
        pj = pkg / "dist" / "package.json"
        if make == "devzero":
            pj.symlink_to("/dev/zero")
        elif make == "fifo":
            os.mkfifo(pj)
        else:
            pj.write_text('{"name": "@schist/mcp-server", "x": "' + "a" * 2000
                          + '"}')
            real = d._read_regular_file
            monkeypatch.setattr(d, "_read_regular_file",
                                lambda p, limit: real(p, min(limit, 1000)))
        self._claude_json(home, {"evil": {
            "command": "node", "args": [str(pkg / "dist" / "index.js"),
                                        str(vault)]}})
        r = check_vault_access(str(vault))
        assert r.status == "FAIL", r

    @pytest.mark.parametrize("make", ["devzero", "fifo"])
    def test_config_that_is_not_a_regular_file_is_skipped(
            self, home, vault, make):
        cfg = vault / ".mcp.json"
        if make == "devzero":
            cfg.symlink_to("/dev/zero")
        else:
            os.mkfifo(cfg)
        assert check_vault_access(str(vault)).status == "PASS"

    def test_config_too_large_warns(self, home, vault, monkeypatch):
        import schist.doctor as d
        monkeypatch.setattr(d, "_MCP_CONFIG_MAX", 100)
        self._claude_json(home, {"a": {"command": "x" * 200}})
        r = check_vault_access(str(vault))
        assert r.status == "WARN", r
        assert "too large to check" in r.message

    def test_scan_budget_reports_instead_of_scanning(self, home, vault,
                                                     monkeypatch):
        import schist.doctor as d
        real = d._ScanBudget
        monkeypatch.setattr(d, "_ScanBudget", lambda: real(3))
        self._claude_json(home, {f"s{i}": self._fs(f"/srv/{i}")
                                 for i in range(10)})
        r = check_vault_access(str(vault))
        assert r.status == "WARN", r
        assert "more path-like values than doctor checks" in r.message

    @pytest.mark.parametrize("args", [
        ["--profile", "notes"], ["--enable=notes"], ["--scope", "notes"],
        ["run", "-v", "notes:/data", "img"],
    ])
    def test_option_values_are_not_bare_paths(self, home, vault, args):
        (vault / "notes").mkdir()
        self._claude_json(home, {}, projects={
            str(vault): {"mcpServers": {"srv": {"command": "srv",
                                                "args": args}}}})
        assert check_vault_access(str(vault)).status == "PASS"

    def test_positional_bare_name_counts(self, home, vault):
        (vault / "notes").mkdir()
        self._claude_json(home, {}, projects={
            str(vault): {"mcpServers": {"fs": self._fs("notes")}}})
        assert check_vault_access(str(vault)).status == "FAIL"

    def test_installed_other_binary_is_not_the_schist_entry(self, home, vault):
        from schist.doctor import _discover_mcp_schist_entries
        self._claude_json(home, {"fs": {
            "command": "mcp-server-filesystem", "args": [str(vault)]}})
        assert _discover_mcp_schist_entries(None) == []
        assert check_vault_access(str(vault)).status == "FAIL"

    def test_claude_science_entry_proven_not_schist_is_dropped(self, home,
                                                                vault):
        from schist.doctor import _discover_mcp_schist_entries
        self._write(home / ".claude-science" / "mcp" / "local-mcp.json",
                    json.dumps({"servers": [{"name": "schist-fs",
                                             **self._fs(str(vault))}]}))
        assert _discover_mcp_schist_entries(None) == []

    def test_placeholder_filled_from_the_servers_own_env(self, home, vault,
                                                         monkeypatch):
        monkeypatch.delenv("AUTH_HEADER", raising=False)
        self._claude_json(home, {"remote": {
            "command": "npx",
            "args": ["mcp-remote", "https://x.example/mcp", "--header",
                     "Authorization:${AUTH_HEADER}"],
            "env": {"AUTH_HEADER": "Bearer t"}}})
        assert check_vault_access(str(vault)).status == "PASS"

    def test_env_vars_follow_the_inherited_key_rule(self, home, vault,
                                                    monkeypatch):
        self._write(home / ".codex" / "config.toml",
                    '[mcp_servers.x]\ncommand = "srv"\nenv_vars = ["HOME"]\n')
        assert check_vault_access(str(vault)).status == "PASS"

    @pytest.mark.parametrize("server", [
        {"command": "sh", "args": ["-c", "cat '{v}/x'"]},
        {"command": "bash", "args": ["-c", 'cd "{v}" && exec srv']},
        {"command": "srv", "args": ["--root={url}"]},
    ])
    def test_spaced_vault_in_shell_words_and_embedded_urls(
            self, home, spaced, server):
        from urllib.parse import quote
        text = json.dumps(server).replace("{v}", str(spaced)).replace(
            "{url}", "file://" + quote(str(spaced)))
        self._claude_json(home, {"srv": json.loads(text)})
        assert check_vault_access(str(spaced)).status == "FAIL"

    def test_duplicate_allowlist_name_is_not_called_a_non_string(
            self, home, vault):
        self._allow(vault, "allowed_mcp_servers: [fs, fs]\n")
        self._claude_json(home, {"fs": self._fs(str(vault))})
        assert check_vault_access(str(vault)).status == "PASS"

    @pytest.mark.parametrize("args", [
        ["--registry", "https://registry.example", "@schist/mcp-server"],
        ["-y", "--cache", "/tmp/c", "@schist/mcp-server@0.3.0"],
    ])
    def test_npx_option_values_are_not_the_package(self, home, vault, args):
        self._claude_json(home, {"kb": {
            "command": "npx", "args": args,
            "env": {"SCHIST_VAULT_PATH": str(vault)}}})
        assert check_vault_access(str(vault)).status == "PASS"

    def test_npx_tsx_running_schist_source_is_schist(self, home, vault):
        pkg = home / "src" / "schist" / "mcp-server"
        self._write(pkg / "package.json", '{"name": "@schist/mcp-server"}')
        self._write(pkg / "src" / "index.ts", "")
        self._claude_json(home, {"dev": {
            "command": "npx", "args": ["tsx", str(pkg / "src" / "index.ts")],
            "env": {"SCHIST_VAULT_PATH": str(vault)}}})
        assert check_vault_access(str(vault)).status == "PASS"

    def test_macos_wiring_folds_case_end_to_end(self, home, monkeypatch):
        import schist.doctor as d
        vault = home / "Notes" / "schist-vault"
        vault.mkdir(parents=True)
        self._claude_json(home, {"fs": self._fs(str(home / "notes"))})
        monkeypatch.setattr(d.sys, "platform", "linux")
        assert check_vault_access(str(vault)).status == "PASS"
        monkeypatch.setattr(d.sys, "platform", "darwin")
        assert check_vault_access(str(vault)).status == "FAIL"

    def test_macos_inherited_key_folds_case_end_to_end(self, home, monkeypatch):
        import schist.doctor as d
        vault = home / "Notes" / "schist-vault"
        vault.mkdir(parents=True)
        self._claude_json(home, {"py": {"command": "python3", "env": {
            "HOME": str(home / "notes" / "SCHIST-VAULT")}}})
        monkeypatch.setattr(d.sys, "platform", "darwin")
        assert check_vault_access(str(vault)).status == "FAIL"

    def test_cwd_with_an_unset_variable_makes_dot_unresolvable(
            self, home, vault, monkeypatch):
        monkeypatch.delenv("NOT_SET_CWD", raising=False)
        self._write(home / ".codex" / "config.toml",
                    '[mcp_servers.fs]\ncommand = "npx"\nargs = ["."]\n'
                    'cwd = "${NOT_SET_CWD}"\n')
        r = check_vault_access(str(vault))
        assert r.status == "WARN", r
        assert "relative path" in r.message

    def test_variable_in_command_is_expanded(self, home, vault, monkeypatch):
        monkeypatch.setenv("VAULT_DIR", str(vault))
        self._claude_json(home, {"script": {
            "command": "${VAULT_DIR}/tools/serve.sh"}})
        r = check_vault_access(str(vault))
        assert r.status == "FAIL", r
        assert "script (command)" in r.message

    def test_odd_variable_names_are_not_printed(self, home, vault):
        self._claude_json(home, {"fs": self._fs("${pa ss}/x")})
        r = check_vault_access(str(vault))
        assert r.status == "WARN", r
        assert "pa ss" not in r.message
        assert "cannot expand a variable" in r.message

    def test_fix_lines_mention_disabling_and_the_allowlist(self, home, vault):
        self._claude_json(home, {"fs": self._fs(str(vault))})
        fix = check_vault_access(str(vault)).fix
        assert "`disabledMcpjsonServers`" in fix and "`enabled = false`" in fix
        self._claude_json(home, {"fs": self._fs(".")})
        assert "allowed_mcp_servers" in check_vault_access(str(vault)).fix

    # --- round-4 review cases ----------------------------------------

    @pytest.mark.parametrize("where", ["env", "args"])
    def test_pass_through_placeholder_is_expanded_from_the_environment(
            self, home, vault, monkeypatch, where):
        monkeypatch.setenv("FS_ROOT", str(vault))
        server = {"command": "srv", "env": {"FS_ROOT": "${FS_ROOT}"}}
        if where == "args":
            server["args"] = ["${FS_ROOT}"]
        self._claude_json(home, {"fs": server})
        assert check_vault_access(str(vault)).status == "FAIL"

    def test_pass_through_placeholder_unset_warns(self, home, vault,
                                                  monkeypatch):
        monkeypatch.delenv("FS_ROOT", raising=False)
        self._claude_json(home, {"fs": {
            "command": "srv", "args": ["${FS_ROOT}"],
            "env": {"FS_ROOT": "${FS_ROOT}"}}})
        assert check_vault_access(str(vault)).status == "WARN"

    def test_pass_through_home_still_counts_as_home(self, home, vault):
        self._claude_json(home, {"fs": {
            "command": "npx", "args": ["-y", "server-filesystem", "${HOME}"],
            "env": {"HOME": "${HOME}"}}})
        assert check_vault_access(str(vault)).status == "FAIL"

    @pytest.mark.parametrize("launcher", [
        ["singularity", "exec", "--bind", "{v}:/vault", "schist.sif", "node"],
        ["apptainer", "exec", "schist.sif", "node"],
        ["/usr/bin/env", "node"],
    ])
    def test_launcher_running_schist_is_schist(self, home, vault, schist_js,
                                               launcher):
        from schist.doctor import _discover_mcp_schist_entries
        cmd = [x.format(v=vault) for x in launcher]
        self._claude_json(home, {"schist": {
            "command": cmd[0], "args": [*cmd[1:], str(schist_js)]}})
        assert check_vault_access(str(vault)).status == "PASS"
        assert [n for _c, n, _e in _discover_mcp_schist_entries(None)] == [
            "schist"]

    def test_launcher_running_another_package_is_not_schist(self, home, vault):
        pkg = home / "src" / "other"
        self._write(pkg / "package.json", '{"name": "other-mcp"}')
        self._write(pkg / "dist" / "index.js", "")
        self._claude_json(home, {"schist": {
            "command": "/usr/bin/env",
            "args": ["node", str(pkg / "dist" / "index.js"), str(vault)]}})
        assert check_vault_access(str(vault)).status == "FAIL"

    @pytest.mark.parametrize("args", [
        ["--dir", "notes/sub"], ["--root=notes/sub"], ["--", "notes"],
    ])
    def test_relative_paths_given_through_options_count(self, home, vault,
                                                        args):
        (vault / "notes" / "sub").mkdir(parents=True)
        self._claude_json(home, {}, projects={
            str(vault): {"mcpServers": {"srv": {"command": "srv",
                                                "args": args}}}})
        assert check_vault_access(str(vault)).status == "FAIL"

    def test_ancestor_mcp_json_does_not_exhaust_the_budget(self, home,
                                                           monkeypatch):
        import schist.doctor as d
        real = d._ScanBudget
        monkeypatch.setattr(d, "_ScanBudget", lambda: real(200))
        vault = home / "schist-vault"
        vault.mkdir()
        self._write(home / ".mcp.json", json.dumps({"mcpServers": {
            f"s{i}": self._fs(f"/srv/{i}") for i in range(4)}}))
        projects = {}
        for i in range(100):
            (home / "p" / str(i)).mkdir(parents=True)
            projects[str(home / "p" / str(i))] = {}
        self._claude_json(home, {}, projects=projects)
        r = check_vault_access(str(vault))
        assert r.status == "PASS", r

    def test_budget_warn_fix_does_not_say_remove(self, home, vault,
                                                 monkeypatch):
        import schist.doctor as d
        real = d._ScanBudget
        monkeypatch.setattr(d, "_ScanBudget", lambda: real(2))
        self._claude_json(home, {f"s{i}": self._fs(f"/srv/{i}")
                                 for i in range(5)})
        r = check_vault_access(str(vault))
        assert r.status == "WARN"
        assert "remove" not in r.fix.lower()
        assert "by hand" in r.fix

    @pytest.mark.parametrize("where", ["user", "project"])
    @pytest.mark.parametrize("fname", ["settings.json", "settings.local.json"])
    def test_disabled_list_in_claude_settings_is_honored(self, home, vault,
                                                         where, fname):
        self._write(vault / ".mcp.json",
                    json.dumps({"mcpServers": {"fs": self._fs(".")}}))
        folder = home if where == "user" else vault
        self._write(folder / ".claude" / fname,
                    json.dumps({"disabledMcpjsonServers": ["fs"]}))
        assert check_vault_access(str(vault)).status == "PASS"

    def test_user_settings_follow_claude_config_dir(self, home, vault,
                                                    tmp_path, monkeypatch):
        self._write(vault / ".mcp.json",
                    json.dumps({"mcpServers": {"fs": self._fs(".")}}))
        # A stale ~/.claude/settings.json is not the one Claude Code reads.
        self._write(home / ".claude" / "settings.json",
                    json.dumps({"disabledMcpjsonServers": ["fs"]}))
        cfg = tmp_path / "cfg"
        cfg.mkdir()
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
        assert check_vault_access(str(vault)).status == "FAIL"
        self._write(cfg / "settings.json",
                    json.dumps({"disabledMcpjsonServers": ["fs"]}))
        assert check_vault_access(str(vault)).status == "PASS"

    def test_project_settings_files_are_not_counted_as_mcp_configs(
            self, home, vault):
        # A project's .claude/settings*.json is read only for its disabled
        # list, so it is not one of the MCP config files counted.
        code = home / "code"
        self._write(code / ".claude" / "settings.json", "{}")
        self._claude_json(home, {}, projects={str(code): {}})
        r = check_vault_access(str(vault))
        assert "(1 config file(s) read)" in r.message, r

    @pytest.mark.parametrize("command,env,kept", [
        ("/opt/bin/run-schist", None, True),
        ("/opt/bin/start.sh", None, True),
        ("/opt/bin/start", {"SCHIST_VAULT_PATH": "/v"}, True),
        ("/opt/bin/start", None, False),
    ])
    def test_wrapper_arms_each_keep_the_entry(self, home, vault, command, env,
                                              kept):
        from schist.doctor import _discover_mcp_schist_entries
        cfg = {"command": command, "args": ["schist"]}
        if env:
            cfg["env"] = env
        self._claude_json(home, {"kb": cfg})
        found = [n for _c, n, _e in _discover_mcp_schist_entries(None)]
        assert (found == ["kb"]) is kept

    def test_tsx_command_running_schist_source_is_schist(self, home, vault):
        pkg = home / "src" / "schist" / "mcp-server"
        self._write(pkg / "package.json", '{"name": "@schist/mcp-server"}')
        self._write(pkg / "src" / "index.ts", "")
        self._claude_json(home, {"dev": {
            "command": "tsx", "args": [str(pkg / "src" / "index.ts")],
            "env": {"SCHIST_VAULT_PATH": str(vault)}}})
        assert check_vault_access(str(vault)).status == "PASS"

    def test_cwd_with_an_unset_variable_drops_the_project_base(
            self, home, vault, monkeypatch):
        monkeypatch.delenv("NOT_SET_CWD2", raising=False)
        self._claude_json(home, {}, projects={str(vault): {"mcpServers": {
            "fs": {"command": "npx", "args": ["."],
                   "cwd": "${NOT_SET_CWD2}"}}}})
        r = check_vault_access(str(vault))
        assert r.status == "WARN", r

    def test_variable_in_command_names_the_runner(self, home, vault, schist_js,
                                                  monkeypatch):
        monkeypatch.setenv("NODE_BIN", "/usr/local/bin/node")
        self._claude_json(home, {"kb": {
            "command": "${NODE_BIN}", "args": [str(schist_js)],
            "env": {"SCHIST_VAULT_PATH": str(vault)}}})
        assert check_vault_access(str(vault)).status == "PASS"

    # --- round-5 review cases ----------------------------------------

    def test_launcher_running_an_unidentified_script_is_not_schist(
            self, home, vault):
        from schist.doctor import _discover_mcp_schist_entries
        self._claude_json(home, {"notes": {
            "command": "singularity",
            "args": ["exec", "--bind", f"{vault}:/vault", "fs.sif", "node",
                     "/app/dist/index.js"]}})
        assert _discover_mcp_schist_entries(None) == []

    def test_launcher_running_a_missing_schist_build_can_still_be_schist(
            self, home, vault):
        from schist.doctor import _discover_mcp_schist_entries
        self._claude_json(home, {"schist": {
            "command": "singularity",
            "args": ["exec", "schist.sif", "node",
                     "/opt/schist/mcp-server/dist/index.js"]}})
        assert [n for _c, n, _e in _discover_mcp_schist_entries(None)] == [
            "schist"]

    def test_existence_probes_count_against_the_budget(self, home, vault,
                                                       monkeypatch):
        import schist.doctor as d
        real = d._ScanBudget
        monkeypatch.setattr(d, "_ScanBudget", lambda: real(3))
        self._claude_json(home, {}, projects={str(vault): {"mcpServers": {
            "srv": {"command": "srv",
                    "args": [f"--x=no/such/{i}" for i in range(10)]}}}})
        r = check_vault_access(str(vault))
        assert r.status == "WARN", r
        assert "it stopped at" in r.message and "srv" in r.message
        assert "did not reach" in r.fix

    def test_parse_fix_only_for_files_that_cannot_be_parsed(
            self, home, vault, monkeypatch):
        import schist.doctor as d
        monkeypatch.setattr(d, "_MCP_CONFIG_MAX", 100)
        self._claude_json(home, {"a": {"command": "x" * 200}})
        r = check_vault_access(str(vault))
        assert "cannot be parsed" not in r.fix
        assert "too large to check by hand" in r.fix

    def test_variable_in_npx_command_names_the_runner(self, home, vault,
                                                      monkeypatch):
        monkeypatch.setenv("NPX_BIN", "/usr/local/bin/npx")
        self._claude_json(home, {"kb": {
            "command": "${NPX_BIN}", "args": ["-y", "@schist/mcp-server"],
            "env": {"SCHIST_VAULT_PATH": str(vault)}}})
        assert check_vault_access(str(vault)).status == "PASS"

    def test_run_doctor_includes_the_check(self, home, vault, capsys):
        self._claude_json(home, {"fs": self._fs(str(vault))})
        results = run_doctor(str(vault), None)
        assert any(r.label == "Vault access" and r.status == "FAIL"
                   for r in results)


class TestCheckMcpConnectionsRule:
    """The built MCP server carries CONNECTIONS_RULE_VERSION; doctor warns
    when it differs from ingest.py's, or is missing (an older server)."""

    def _setup(self, tmp_path: Path, monkeypatch, js: str | None) -> None:
        dist_dir = tmp_path / "mcp" / "dist"
        dist_dir.mkdir(parents=True)
        (dist_dir / "index.js").write_text("// stub\n")
        if js is not None:
            (dist_dir / "markdown-parser.js").write_text(js)
        (tmp_path / ".claude.json").write_text(json.dumps({
            "mcpServers": {"schist": {"command": "node", "args": [str(dist_dir / "index.js")]}}
        }))
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)

    def test_pass_when_versions_match(self, tmp_path, monkeypatch):
        from schist.doctor import check_mcp_connections_rule
        from schist.ingest import CONNECTIONS_RULE_VERSION

        self._setup(tmp_path, monkeypatch, f"export const CONNECTIONS_RULE_VERSION = {CONNECTIONS_RULE_VERSION};\n")
        r = check_mcp_connections_rule(None)
        assert r.status == "PASS", r.message

    def test_warn_when_versions_differ(self, tmp_path, monkeypatch):
        from schist.doctor import check_mcp_connections_rule
        from schist.ingest import CONNECTIONS_RULE_VERSION

        self._setup(tmp_path, monkeypatch, f"export const CONNECTIONS_RULE_VERSION = {CONNECTIONS_RULE_VERSION + 1};\n")
        r = check_mcp_connections_rule(None)
        assert r.status == "WARN"
        assert f"rule v{CONNECTIONS_RULE_VERSION + 1}" in r.message

    def test_warn_when_server_has_no_version(self, tmp_path, monkeypatch):
        from schist.doctor import check_mcp_connections_rule

        self._setup(tmp_path, monkeypatch, "export function parseConnections() {}\n")
        r = check_mcp_connections_rule(None)
        assert r.status == "WARN"
        assert "predates the shared" in r.message

    def _dist(self, tmp_path: Path, version: int) -> Path:
        dist = tmp_path / "pkg" / "dist"
        dist.mkdir(parents=True)
        (dist / "index.js").write_text("// stub\n")
        (dist / "markdown-parser.js").write_text(f"export const CONNECTIONS_RULE_VERSION = {version};\n")
        return dist

    def _config(self, tmp_path: Path, monkeypatch, entry: dict) -> None:
        (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": {"schist": entry}}))
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        monkeypatch.setattr("schist.mcp_locate._npm_global_entry", lambda: None)

    def test_follows_a_symlinked_entry(self, tmp_path, monkeypatch):
        from schist.doctor import check_mcp_connections_rule

        dist = self._dist(tmp_path, 1)
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        (bin_dir / "schist-mcp.js").symlink_to(dist / "index.js")
        self._config(tmp_path, monkeypatch, {"command": "node", "args": [str(bin_dir / "schist-mcp.js")]})
        r = check_mcp_connections_rule(None)
        assert r.status == "WARN", r.message
        assert "rule v1" in r.message

    def test_finds_a_bare_command_on_path(self, tmp_path, monkeypatch):
        from schist.doctor import check_mcp_connections_rule

        dist = self._dist(tmp_path, 1)
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        link = bin_dir / "schist-mcp"
        link.symlink_to(dist / "index.js")
        (dist / "index.js").chmod(0o755)
        monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
        self._config(tmp_path, monkeypatch, {"command": "schist-mcp", "args": []})
        r = check_mcp_connections_rule(None)
        assert r.status == "WARN", r.message
        assert "rule v1" in r.message

    def test_npx_is_not_read_from_the_npm_global_install(self, tmp_path, monkeypatch):
        """npx runs the package from its own cache; an in-sync global install
        must not make the entry pass."""
        from schist.doctor import check_mcp_connections_rule
        from schist.ingest import CONNECTIONS_RULE_VERSION

        dist = self._dist(tmp_path, CONNECTIONS_RULE_VERSION)
        self._config(tmp_path, monkeypatch, {"command": "npx", "args": ["-y", "@schist/mcp-server"]})
        monkeypatch.setattr("schist.mcp_locate._npm_global_entry", lambda: dist / "index.js")
        r = check_mcp_connections_rule(None)
        assert r.status == "WARN", r.message
        assert "cannot find the configured MCP server" in r.message

    @pytest.mark.parametrize(
        "entry",
        [
            {"command": "node", "args": ["/opt/x\u0000y/dist/index.js"]},
            {"command": "/opt/a\u0000b/bin/schist-mcp", "args": []},
        ],
        ids=["nul-in-args", "nul-in-command"],
    )
    def test_warn_when_a_configured_path_holds_a_nul_byte(self, tmp_path, monkeypatch, entry):
        """resolve() raises ValueError on a NUL byte; doctor reports the
        server as unreadable instead of stopping with a traceback."""
        from schist.doctor import check_mcp_connections_rule

        self._config(tmp_path, monkeypatch, entry)
        r = check_mcp_connections_rule(None)
        assert r.status == "WARN", r.message
        assert "cannot find the configured MCP server" in r.message

    def test_warn_when_the_configured_server_cannot_be_read(self, tmp_path, monkeypatch):
        from schist.doctor import check_mcp_connections_rule

        self._config(tmp_path, monkeypatch, {"command": "node", "args": [str(tmp_path / "gone" / "index.js")]})
        r = check_mcp_connections_rule(None)
        assert r.status == "WARN", r.message
        assert "rule is unknown" in r.message

        # A script with no markdown-parser.js beside it or above it is not a
        # server doctor can read: it reports the server's files as not found,
        # not a markdown-parser.js path that does not exist (#856).
        dist = self._dist(tmp_path, 2)
        (dist / "markdown-parser.js").unlink()
        self._config(tmp_path, monkeypatch, {"command": "node", "args": [str(dist / "index.js")]})
        r = check_mcp_connections_rule(None)
        assert r.status == "WARN", r.message
        assert "cannot find the configured MCP server's files" in r.message
        assert "markdown-parser.js" not in r.message

    def test_skips_the_value_of_a_node_require_option(self, tmp_path, monkeypatch):
        from schist.doctor import check_mcp_connections_rule

        dist = self._dist(tmp_path, 1)
        self._config(tmp_path, monkeypatch, {
            "command": "node", "args": ["-r", "dotenv/config", str(dist / "index.js")],
        })
        r = check_mcp_connections_rule(None)
        assert r.status == "WARN", r.message
        assert "rule v1" in r.message

    def test_skips_the_value_of_a_node_preload_with_a_script_suffix(self, tmp_path, monkeypatch):
        from schist.doctor import check_mcp_connections_rule

        dist = self._dist(tmp_path, 1)
        (tmp_path / "pre.mjs").write_text("")
        self._config(tmp_path, monkeypatch, {
            "command": "node", "args": ["--import", str(tmp_path / "pre.mjs"), str(dist / "index.js")],
        })
        r = check_mcp_connections_rule(None)
        assert r.status == "WARN", r.message
        assert "rule v1" in r.message

    @pytest.mark.parametrize("flags", [
        ["-e", "console.log(1)"], ["--eval", "1"], ["--eval=1"], ["-p", "1"], ["--print", "1"],
        ["-pe", "1"], ["--run", "start"], ["--test"], ["--check"],
    ], ids=lambda f: " ".join(f))
    def test_node_running_something_other_than_a_file_is_not_read_as_that_file(
        self, tmp_path, monkeypatch, flags,
    ):
        """node -e "<code>" <dist>/index.js runs the code, not the file: an
        in-sync build named there must not make doctor PASS."""
        from schist.doctor import check_mcp_connections_rule
        from schist.ingest import CONNECTIONS_RULE_VERSION

        dist = self._dist(tmp_path, CONNECTIONS_RULE_VERSION)
        self._config(tmp_path, monkeypatch, {
            "command": "node", "args": [*flags, str(dist / "index.js")],
        })
        r = check_mcp_connections_rule(None)
        assert r.status == "WARN", r.message
        assert "cannot find the configured MCP server's files" in r.message

    @pytest.mark.parametrize("option", [
        "--cpu-prof-dir", "--diagnostic-dir", "--report-dir", "--unhandled-rejections",
        "--dns-result-order", "--max-http-header-size", "--experimental-default-type",
    ])
    def test_skips_the_value_of_other_node_value_options(self, tmp_path, monkeypatch, option):
        from schist.doctor import check_mcp_connections_rule

        from schist.ingest import CONNECTIONS_RULE_VERSION

        # The option's value is a script-suffixed file beside an in-sync
        # build; the server node runs is the old one that follows.
        (tmp_path / "good").mkdir()
        (tmp_path / "old").mkdir()
        good = self._dist(tmp_path / "good", CONNECTIONS_RULE_VERSION)
        (good / "x.js").write_text("")
        bad = self._dist(tmp_path / "old", 1)
        self._config(tmp_path, monkeypatch, {
            "command": "node", "args": [option, str(good / "x.js"), str(bad / "index.js")],
        })
        r = check_mcp_connections_rule(None)
        assert r.status == "WARN", r.message
        assert "rule v1" in r.message

    @pytest.mark.parametrize("option", ["--import", "--env_file", "--cpu_prof_dir", "--cpu-prof_dir"])
    def test_node_long_options_with_underscores_are_read_as_dashes(self, tmp_path, monkeypatch, option):
        """node reads _ and - alike in long option names, so --cpu_prof_dir
        takes the next argument as its value just as --cpu-prof-dir does."""
        from schist.ingest import CONNECTIONS_RULE_VERSION
        from schist.doctor import check_mcp_connections_rule

        (tmp_path / "good").mkdir()
        (tmp_path / "old").mkdir()
        good = self._dist(tmp_path / "good", CONNECTIONS_RULE_VERSION)
        (good / "x.js").write_text("")
        bad = self._dist(tmp_path / "old", 1)
        self._config(tmp_path, monkeypatch, {
            "command": "node", "args": [option, str(good / "x.js"), str(bad / "index.js")],
        })
        r = check_mcp_connections_rule(None)
        assert r.status == "WARN", r.message
        assert "rule v1" in r.message

    def test_node_eval_with_underscore_spelling_has_no_script(self):
        from schist.doctor import _node_script

        assert _node_script(["--eval", "1", "/g/dist/index.js"]) is None
        assert _node_script(["--eval=1", "/g/dist/index.js"]) is None

    def test_options_after_the_script_are_the_scripts_own(self, tmp_path, monkeypatch):
        """A flag after an extensionless bin (-p 3000, --run x) is an argument
        of the server, not a node option: it must not hide the server."""
        from schist.doctor import check_mcp_connections_rule

        dist = self._dist(tmp_path, 1)
        link = tmp_path / "schist-mcp"
        link.symlink_to(dist / "index.js")
        for tail in (["-p", "3000"], ["--eval", "x"], ["--test"], ["--config", "c.js"]):
            self._config(tmp_path, monkeypatch, {"command": "node", "args": [str(link), *tail]})
            r = check_mcp_connections_rule(None)
            assert r.status == "WARN", r.message
            assert "rule v1" in r.message, (tail, r.message)

    def test_unwraps_an_env_wrapper(self, tmp_path, monkeypatch):
        from schist.doctor import check_mcp_connections_rule

        dist = self._dist(tmp_path, 1)
        self._config(tmp_path, monkeypatch, {
            "command": "/usr/bin/env",
            "args": ["-u", "DEBUG", "SCHIST_VAULT_PATH=/v", "node", str(dist / "index.js")],
        })
        r = check_mcp_connections_rule(None)
        assert r.status == "WARN", r.message
        assert "rule v1" in r.message

    def _versioned_dist(self, tmp_path: Path, rule: int, version: str) -> Path:
        dist = self._dist(tmp_path, rule)
        (dist.parent / "package.json").write_text(json.dumps({"version": version}))
        return dist

    def test_npx_pinned_to_the_global_version_is_still_unknown(self, tmp_path, monkeypatch):
        from schist.doctor import check_mcp_connections_rule
        from schist.ingest import CONNECTIONS_RULE_VERSION

        dist = self._versioned_dist(tmp_path, CONNECTIONS_RULE_VERSION, "0.3.1")
        self._config(tmp_path, monkeypatch, {"command": "npx", "args": ["-y", "@schist/mcp-server@0.3.1"]})
        monkeypatch.setattr("schist.mcp_locate._npm_global_entry", lambda: dist / "index.js")
        r = check_mcp_connections_rule(None)
        assert r.status == "WARN", r.message
        assert "npx runs @schist/mcp-server@0.3.1" in r.message

    def test_npx_pinned_to_another_version_is_not_read_from_the_global_install(self, tmp_path, monkeypatch):
        from schist.doctor import check_mcp_connections_rule
        from schist.ingest import CONNECTIONS_RULE_VERSION

        # The global install is in sync, but npx runs 0.3.0 from its cache.
        dist = self._versioned_dist(tmp_path, CONNECTIONS_RULE_VERSION, "0.3.1")
        self._config(tmp_path, monkeypatch, {"command": "npx", "args": ["-y", "@schist/mcp-server@0.3.0"]})
        monkeypatch.setattr("schist.mcp_locate._npm_global_entry", lambda: dist / "index.js")
        r = check_mcp_connections_rule(None)
        assert r.status == "WARN", r.message
        assert "npx runs @schist/mcp-server@0.3.0" in r.message

    @pytest.mark.parametrize("make_entry", [
        lambda wrapper, dist: {"command": str(wrapper), "args": []},
        lambda wrapper, dist: {"command": "bash", "args": ["-c", f"node {dist / 'index.js'}"]},
        lambda wrapper, dist: {"command": "bunx", "args": ["@schist/mcp-server@0.3.0"]},
        lambda wrapper, dist: {"command": "bunx", "args": ["@schist/mcp-server"]},
        lambda wrapper, dist: {"command": "pnpx", "args": ["@schist/mcp-server"]},
    ], ids=["wrapper-script", "bash-c", "bunx-pinned", "bunx-unpinned", "pnpx-unpinned"])
    def test_a_command_doctor_cannot_follow_is_not_read_from_the_global_install(
        self, tmp_path, monkeypatch, make_entry,
    ):
        """The npm global install stands in only for npx running
        @schist/mcp-server. A wrapper, a shell command, or bunx/pnpx (which
        run their own cache, not the npm global tree) must not PASS from an
        in-sync global."""
        from schist.doctor import check_mcp_connections_rule
        from schist.ingest import CONNECTIONS_RULE_VERSION

        old = tmp_path / "old"
        old.mkdir()
        old_dist = self._dist(old, 1)
        glob = tmp_path / "glob"
        glob.mkdir()
        global_dist = self._versioned_dist(glob, CONNECTIONS_RULE_VERSION, "0.3.1")
        wrapper = tmp_path / "run-schist.sh"
        wrapper.write_text(f"#!/bin/sh\nexec node {old_dist / 'index.js'}\n")
        wrapper.chmod(0o755)
        self._config(tmp_path, monkeypatch, make_entry(wrapper, old_dist))
        monkeypatch.setattr("schist.mcp_locate._npm_global_entry", lambda: global_dist / "index.js")
        r = check_mcp_connections_rule(None)
        assert r.status == "WARN", r.message

    def test_npx_package_option_pin_is_read(self, tmp_path, monkeypatch):
        from schist.doctor import check_mcp_connections_rule
        from schist.ingest import CONNECTIONS_RULE_VERSION

        dist = self._versioned_dist(tmp_path, CONNECTIONS_RULE_VERSION, "0.3.1")
        self._config(tmp_path, monkeypatch, {
            "command": "npx", "args": ["-y", "--package=@schist/mcp-server@0.3.0", "schist-mcp"],
        })
        monkeypatch.setattr("schist.mcp_locate._npm_global_entry", lambda: dist / "index.js")
        r = check_mcp_connections_rule(None)
        assert r.status == "WARN", r.message
        assert "npx runs @schist/mcp-server@0.3.0" in r.message
        assert "drop the pin" in (r.fix or "")

    def test_npx_pinned_with_no_global_install(self, tmp_path, monkeypatch):
        from schist.doctor import check_mcp_connections_rule

        self._config(tmp_path, monkeypatch, {"command": "npx", "args": ["-y", "@schist/mcp-server@0.3.0"]})
        r = check_mcp_connections_rule(None)
        assert r.status == "WARN", r.message
        assert "npx runs @schist/mcp-server@0.3.0" in r.message
        assert "global install is" not in r.message

    def test_real_source_carries_the_cli_version(self):
        """The TypeScript source declares the same version as ingest.py, in
        the form the check reads from the build."""
        from schist.doctor import _MCP_RULE_VERSION_RE
        from schist.ingest import CONNECTIONS_RULE_VERSION

        src = (Path(__file__).resolve().parents[2] / "mcp-server" / "src" / "markdown-parser.ts").read_text()
        m = _MCP_RULE_VERSION_RE.search(src)
        assert m is not None and int(m.group(1)) == CONNECTIONS_RULE_VERSION


# ---------------------------------------------------------------------------
# check_hub_axis_grants / check_spoke_sparse_axes (#503)
# ---------------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return r.stdout


class TestHubAxisGrants:
    def _hub(self, tmp_path: Path, schist_yaml: str | None, vault_yaml: str) -> Path:
        """A bare hub whose HEAD holds the given files."""
        work = tmp_path / "work"
        work.mkdir()
        _git(work, "init", "-q", "-b", "main")
        (work / "vault.yaml").write_text(vault_yaml)
        files = ["vault.yaml"]
        if schist_yaml is not None:
            (work / "schist.yaml").write_text(schist_yaml)
            files.append("schist.yaml")
        _git(work, "add", *files)
        _git(work, "-c", "user.name=t", "-c", "user.email=t@example.com",
             "commit", "-q", "-m", "seed")
        hub = tmp_path / "hub.git"
        _git(tmp_path, "clone", "-q", "--bare", str(work), str(hub))
        return hub

    @staticmethod
    def _vault_yaml(write_a, write_b=None) -> str:
        data = {
            "vault_version": 1, "name": "v", "scope_convention": "flat",
            "participants": [{"name": "alpha", "type": "spoke", "default_scope": "global"}],
            "access": {"alpha": {"read": ["*"], "write": write_a}},
        }
        if write_b is not None:
            data["participants"].append(
                {"name": "beta", "type": "spoke", "default_scope": "global"})
            data["access"]["beta"] = {"read": ["*"], "write": write_b}
        return yaml.dump(data)

    def test_skip_without_hub_path(self):
        from schist.doctor import check_hub_axis_grants
        assert check_hub_axis_grants(None).status == "SKIP"

    def test_skip_when_not_a_repo(self, tmp_path):
        from schist.doctor import check_hub_axis_grants
        assert check_hub_axis_grants(str(tmp_path)).status == "SKIP"

    def test_new_axis_nobody_can_write_warns(self, tmp_path):
        from schist.doctor import check_hub_axis_grants
        hub = self._hub(
            tmp_path, "directories: [notes, figures]\n",
            self._vault_yaml(["notes"], ["notes"]))
        r = check_hub_axis_grants(str(hub))
        assert r.status == "WARN"
        assert "figures" in r.message
        assert "notes'" not in r.message
        # No ready-made grant: any command naming the axis would widen a
        # participant to all of it.
        assert "schist hub grant" not in r.fix
        assert "docs/hub-spoke-setup.md" in r.fix

    def test_subpath_grants_make_an_axis_writable(self, tmp_path):
        from schist.doctor import check_hub_axis_grants
        hub = self._hub(
            tmp_path, "directories: [notes, research]\n",
            self._vault_yaml(["research/mario", "notes/mario"], ["research/ana", "notes/ana"]))
        r = check_hub_axis_grants(str(hub))
        assert r.status == "PASS", r.message

    def test_fix_lines_escape_and_quote_vault_names(self, tmp_path):
        from schist.doctor import check_hub_axis_grants
        esc = chr(27)
        hub = self._hub(
            tmp_path, "directories: [notes]\n",
            self._vault_yaml(["notes", "-x", "a b", "it's", f"e{esc}[2J"]))
        r = check_hub_axis_grants(str(hub))
        assert r.status == "WARN"
        assert esc not in r.message + r.fix
        assert "--write='-x'" in r.fix or "--write=-x" in r.fix
        assert "--write='a b'" in r.fix
        assert "--write='it'\"'\"'s'" in r.fix
        assert "e\\x1b[2J" in r.fix
        assert "--write=e" not in r.fix  # no command for the escaped name

    @pytest.mark.parametrize("text,expect", [
        ("directories: {notes: null, figures: figures/}\n", "figures"),
        ("directories: [notes, null, figures]\n", "figures"),
    ])
    def test_null_entries_are_dropped_not_named_none(self, tmp_path, text, expect):
        from schist.doctor import check_hub_axis_grants
        hub = self._hub(tmp_path, text, self._vault_yaml(["notes"]))
        r = check_hub_axis_grants(str(hub))
        assert "None" not in r.message + (r.fix or "")
        assert expect in r.message

    def test_empty_directories_skips_naming_the_file(self, tmp_path):
        from schist.doctor import check_hub_axis_grants
        hub = self._hub(tmp_path, "directories: []\n", self._vault_yaml(["notes"]))
        r = check_hub_axis_grants(str(hub))
        assert r.status == "SKIP" and "schist.yaml" in r.message

    def test_one_writer_is_enough(self, tmp_path):
        from schist.doctor import check_hub_axis_grants
        hub = self._hub(
            tmp_path, "directories: [notes, figures]\n",
            self._vault_yaml(["notes"], ["notes", "figures"]))
        assert check_hub_axis_grants(str(hub)).status == "PASS"

    def test_wildcard_only_distinct_from_narrowed_explicit_grant(self, tmp_path):
        from schist.doctor import check_hub_axis_grants
        hub = self._hub(
            tmp_path, "directories: [notes, figures]\n", self._vault_yaml(["*"], ["notes/project"]))
        r = check_hub_axis_grants(str(hub))
        assert r.status == "WARN"
        assert "axis 'figures' has only wildcard writers" in r.message
        assert "no participant" not in r.message
        assert "notes" not in r.message

    def test_mapping_form_directories_are_read(self, tmp_path):
        from schist.doctor import check_hub_axis_grants
        hub = self._hub(
            tmp_path, "directories:\n  notes: notes/\n  figures: figures/\n",
            self._vault_yaml(["notes"]))
        r = check_hub_axis_grants(str(hub))
        assert r.status == "WARN" and "figures" in r.message

    def test_typo_grant_warns(self, tmp_path):
        from schist.doctor import check_hub_axis_grants
        hub = self._hub(
            tmp_path, "directories: [notes, figures]\n",
            self._vault_yaml(["notes", "figures", "figurse"]))
        r = check_hub_axis_grants(str(hub))
        assert r.status == "WARN"
        assert "figurse" in r.message and "alpha" in r.message
        assert "schist hub revoke" in r.fix

    def test_shared_child_and_infra_scopes_are_not_typos(self, tmp_path):
        from schist.doctor import check_hub_axis_grants
        hub = self._hub(
            tmp_path, "directories: [notes, research, logs]\n",
            self._vault_yaml(["notes", "research", "research/mario", "shared/skills", "shared", "logs"]))
        assert check_hub_axis_grants(str(hub)).status == "PASS"

    def test_infra_axis_is_not_reported_dead(self, tmp_path):
        from schist.doctor import check_hub_axis_grants
        hub = self._hub(
            tmp_path, "directories: [notes, logs, projects]\n", self._vault_yaml(["notes"]))
        assert check_hub_axis_grants(str(hub)).status == "PASS"

    def test_hub_without_schist_yaml_uses_packaged_axes(self, tmp_path):
        from schist.doctor import check_hub_axis_grants
        hub = self._hub(tmp_path, None, self._vault_yaml(["notes", "papers"]))
        r = check_hub_axis_grants(str(hub))
        assert r.status == "WARN" and "research" in r.message

    @pytest.mark.parametrize("text", [
        "directories: [unclosed\n", "- a\n- b\n", "directories: 7\n"])
    def test_unreadable_schist_yaml_names_the_file(self, tmp_path, text):
        from schist.doctor import check_hub_axis_grants
        hub = self._hub(tmp_path, text, self._vault_yaml(["notes"]))
        r = check_hub_axis_grants(str(hub))
        assert r.status == "SKIP"
        assert "schist.yaml" in r.message

    def test_malformed_vault_yaml_skips(self, tmp_path):
        from schist.doctor import check_hub_axis_grants
        hub = self._hub(tmp_path, "directories: [notes]\n", "- not a mapping\n")
        r = check_hub_axis_grants(str(hub))
        assert r.status == "SKIP" and "vault.yaml" in r.message

    def test_vault_derived_names_are_escaped(self, tmp_path):
        from schist.doctor import check_hub_axis_grants
        esc = chr(27)
        hub = self._hub(
            tmp_path, yaml.dump({"directories": ["notes", f"fig{esc}[31mures"]}),
            self._vault_yaml(["notes", f"bad{esc}[2Jscope"]))
        r = check_hub_axis_grants(str(hub))
        assert r.status == "WARN"
        assert esc not in r.message
        assert "\\x1b" in r.message

    def test_registered_with_hub_path(self, tmp_path):
        hub = self._hub(
            tmp_path, "directories: [notes]\n", self._vault_yaml(["notes"]))
        results = run_doctor(None, None, as_json=False, hub_path=str(hub))
        assert "Hub axis grants" in [r.label for r in results]


class TestSpokeSparseAxes:
    def _spoke(self, tmp_path: Path, schist_yaml: str, cone: list[str] | None,
               scope: str = "global") -> Path:
        v = tmp_path / "vault"
        v.mkdir()
        _git(v, "init", "-q", "-b", "main")
        (v / "schist.yaml").write_text(schist_yaml)
        for d in ("notes", "papers", "figures"):
            (v / d).mkdir()
            (v / d / "x.md").write_text("x")
        _git(v, "add", ".")
        _git(v, "-c", "user.name=t", "-c", "user.email=t@example.com",
             "commit", "-q", "-m", "seed")
        if cone is not None:
            _git(v, "sparse-checkout", "init", "--cone")
            _git(v, "sparse-checkout", "set", *cone)
        (v / ".schist").mkdir()
        (v / ".schist" / "spoke.yaml").write_text(
            f"hub: file:///fake\nidentity: alpha\nscope: {scope}\n")
        return v

    def test_skip_without_vault(self):
        from schist.doctor import check_spoke_sparse_axes
        assert check_spoke_sparse_axes(None).status == "SKIP"

    def test_skip_when_not_a_spoke(self, tmp_path):
        from schist.doctor import check_spoke_sparse_axes
        assert check_spoke_sparse_axes(str(tmp_path)).status == "SKIP"

    def test_axis_missing_from_cone_warns_with_the_add_command(self, tmp_path):
        from schist.doctor import check_spoke_sparse_axes
        v = self._spoke(tmp_path, "directories: [notes, papers, figures]\n",
                        ["notes", "papers"])
        r = check_spoke_sparse_axes(str(v))
        assert r.status == "WARN"
        assert "figures" in r.message and "papers" not in r.message
        assert "sparse-checkout add -- figures" in r.fix
        # The remedy it prints works.
        subprocess.run(r.fix.strip("`").split(), check=True, capture_output=True)
        assert check_spoke_sparse_axes(str(v)).status == "PASS"

    def test_every_axis_in_cone_passes(self, tmp_path):
        from schist.doctor import check_spoke_sparse_axes
        v = self._spoke(tmp_path, "directories: [notes, papers, figures]\n",
                        ["notes", "papers", "figures"])
        assert check_spoke_sparse_axes(str(v)).status == "PASS"

    def test_parent_cone_covers_child_axis(self, tmp_path):
        from schist.doctor import check_spoke_sparse_axes
        v = self._spoke(tmp_path, "directories: [notes/project]\n", ["notes"])
        assert check_spoke_sparse_axes(str(v)).status == "PASS"

    def test_non_sparse_clone_skips(self, tmp_path):
        from schist.doctor import check_spoke_sparse_axes
        v = self._spoke(tmp_path, "directories: [notes, figures]\n", None)
        r = check_spoke_sparse_axes(str(v))
        assert r.status == "SKIP" and "sparse" in r.message

    def test_non_cone_sparse_clone_skips(self, tmp_path):
        from schist.doctor import check_spoke_sparse_axes
        v = self._spoke(tmp_path, "directories: [notes, figures]\n", None)
        _git(v, "sparse-checkout", "init", "--no-cone")
        assert check_spoke_sparse_axes(str(v)).status == "SKIP"

    def test_narrow_scope_spoke_skips(self, tmp_path):
        from schist.doctor import check_spoke_sparse_axes
        v = self._spoke(tmp_path, "directories: [notes, figures]\n", ["notes"],
                        scope="notes")
        r = check_spoke_sparse_axes(str(v))
        assert r.status == "SKIP" and "scope" in r.message

    def test_unreadable_schist_yaml_names_the_file(self, tmp_path):
        from schist.doctor import check_spoke_sparse_axes
        v = self._spoke(tmp_path, "directories: [unclosed\n", ["notes"])
        r = check_spoke_sparse_axes(str(v))
        assert r.status == "SKIP" and "schist.yaml" in r.message

    def test_absent_schist_yaml_falls_back_to_the_packaged_axes(self, tmp_path):
        from schist.doctor import check_spoke_sparse_axes
        v = self._spoke(tmp_path, "directories: [notes]\n", ["notes"])
        (v / "schist.yaml").unlink()
        r = check_spoke_sparse_axes(str(v))
        # The packaged axes include research, which this cone lacks.
        assert r.status == "WARN"
        assert "research" in r.message and "sparse-checkout add" in r.fix

    def test_mapping_form_directories_are_the_vaults_axes(self, tmp_path):
        from schist.doctor import check_spoke_sparse_axes
        v = self._spoke(tmp_path, "directories:\n  notes: notes/\n  figures: figures/\n",
                        ["notes"])
        r = check_spoke_sparse_axes(str(v))
        assert r.status == "WARN"
        assert "figures" in r.message and "research" not in r.message

    def test_empty_directories_skips_naming_the_file(self, tmp_path):
        from schist.doctor import check_spoke_sparse_axes
        v = self._spoke(tmp_path, "directories: []\n", ["notes"])
        r = check_spoke_sparse_axes(str(v))
        assert r.status == "SKIP" and "schist.yaml" in r.message

    def test_null_entry_is_dropped_not_named_none(self, tmp_path):
        from schist.doctor import check_spoke_sparse_axes
        v = self._spoke(tmp_path, "directories: [notes, null, figures]\n", ["notes"])
        r = check_spoke_sparse_axes(str(v))
        assert r.status == "WARN" and "None" not in r.message + r.fix

    def test_list_and_mapping_forms_give_the_same_axes(self):
        from schist.doctor import _axis_dirs_from_text
        assert (_axis_dirs_from_text("directories: [notes, research/ai, figures/]\n", "f")
                == _axis_dirs_from_text(
                    "directories: {a: notes, b: research/ai, c: figures/}\n", "f")
                == ["notes", "research", "figures"])

    def test_fix_uses_double_dash_and_escapes_names(self, tmp_path):
        from schist.doctor import check_spoke_sparse_axes
        v = self._spoke(tmp_path, "directories: [notes, figures]\n", ["notes"])
        assert "sparse-checkout add -- figures" in check_spoke_sparse_axes(str(v)).fix
        esc = chr(27)
        other = tmp_path / "b"
        other.mkdir()
        v2 = self._spoke(other, yaml.dump({"directories": ["notes", f"a{esc}b"]}),
                         ["notes"])
        r = check_spoke_sparse_axes(str(v2))
        assert esc not in r.message + r.fix
        assert "a\\x1bb" in r.message

    def test_registered_in_run_doctor(self, tmp_path):
        v = self._spoke(tmp_path, "directories: [notes]\n", ["notes"])
        results = run_doctor(str(v), None, as_json=False)
        assert "Spoke sparse checkout" in [r.label for r in results]


class TestNoteReadabilityBranches:
    def _vault(self, tmp_path: Path) -> Path:
        (tmp_path / "schist.yaml").write_text("directories: [notes]\n")
        (tmp_path / "notes").mkdir()
        return tmp_path

    @pytest.mark.parametrize("vault", [None, ""])
    def test_no_vault_skips(self, vault):
        from schist.doctor import check_note_readability
        assert check_note_readability(vault).status == "SKIP"

    def test_missing_or_non_directory_path_skips(self, tmp_path):
        from schist.doctor import check_note_readability
        assert check_note_readability(str(tmp_path / "absent")).status == "SKIP"
        a_file = tmp_path / "file"
        a_file.write_text("x")
        assert check_note_readability(str(a_file)).status == "SKIP"

    def test_a_fifo_named_like_a_note_warns_without_blocking(self, tmp_path):
        from schist.doctor import check_note_readability
        v = self._vault(tmp_path)
        fifo = v / "notes" / "pipe.md"
        os.mkfifo(fifo)
        # If the regular-file guard regresses, the check opens the FIFO; a
        # writer unblocks that open so the test fails instead of hanging.
        threading.Thread(
            target=lambda: os.close(os.open(fifo, os.O_WRONLY)), daemon=True).start()
        r = check_note_readability(str(v))
        assert r.status == "WARN"
        assert "notes/pipe.md: not a regular file" in r.message

    def test_a_symlink_that_leaves_the_vault_is_not_read_or_reported(self, tmp_path):
        # Silently skipping a note that resolves outside the vault is intended.
        from schist.doctor import check_note_readability
        (tmp_path / "vault").mkdir()
        v = self._vault(tmp_path / "vault")
        outside = tmp_path / "outside.md"
        outside.write_bytes(b"bad\xff")
        (v / "notes" / "escaper.md").symlink_to(outside)
        assert check_note_readability(str(v)).status == "PASS"

    def test_a_symlink_inside_the_vault_is_read(self, tmp_path):
        from schist.doctor import check_note_readability
        v = self._vault(tmp_path)
        (v / "notes" / "real.md").write_bytes(b"bad\xff")
        (v / "notes" / "alias.md").symlink_to(v / "notes" / "real.md")
        r = check_note_readability(str(v))
        assert r.status == "WARN" and "notes/alias.md" in r.message


def test_note_readability_finds_non_indexed_invalid_utf8_on_disk(tmp_path):
    from schist.doctor import check_note_readability

    (tmp_path / "schist.yaml").write_text("directories: [notes]\n")
    for directory in ("notes", "other"):
        (tmp_path / directory).mkdir()
        (tmp_path / directory / "bad.md").write_bytes(b"bad\xff")
    (tmp_path / "README.md").write_bytes(b"bad\xff")
    result = check_note_readability(str(tmp_path))
    assert result.status == "WARN"
    assert "notes/bad.md" in result.message
    assert "other/bad.md" not in result.message
    assert "README.md" not in result.message
    (tmp_path / "notes/bad.md").write_text("fixed")
    assert check_note_readability(str(tmp_path)).status == "PASS"


@pytest.mark.parametrize("excluded", [".git", ".GIT"])
def test_note_checks_skip_a_link_into_an_excluded_directory(tmp_path, excluded):
    """Doctor follows ingest, which reads no symlink target in .git or .schist."""
    from schist.doctor import check_note_readability, check_paper_citation_metadata

    (tmp_path / "schist.yaml").write_text("directories: [papers]\n")
    (tmp_path / "papers").mkdir()
    (tmp_path / excluded).mkdir()
    (tmp_path / excluded / "bad").write_bytes(b"bad\xff")
    (tmp_path / "papers" / "leak.md").symlink_to(tmp_path / excluded / "bad")
    assert check_note_readability(str(tmp_path)).status == "PASS"
    assert "leak.md" not in check_paper_citation_metadata(str(tmp_path)).message


class TestCheckStaleAtomicTemps:
    """#448: WARN, never delete, on atomic-write temps orphaned in .schist/tmp."""

    def _old(self, path: Path, age: float = 7200):
        import time
        path.write_text("x")
        t = time.time() - age
        os.utime(path, (t, t))

    def test_no_path_skips(self):
        assert check_stale_atomic_temps(None).status == "SKIP"

    def test_no_staging_dir_passes(self, tmp_path):
        assert check_stale_atomic_temps(str(tmp_path)).status == "PASS"

    def test_fresh_temp_passes(self, tmp_path):
        d = tmp_path / ".schist" / "tmp"
        d.mkdir(parents=True)
        (d / "tmpabcdefgh.tmp").write_text("x")
        assert check_stale_atomic_temps(str(tmp_path)).status == "PASS"

    def test_stale_temp_warns_and_is_kept(self, tmp_path):
        d = tmp_path / ".schist" / "tmp"
        d.mkdir(parents=True)
        stale = d / "tmpabcdefgh.tmp"
        self._old(stale)
        r = check_stale_atomic_temps(str(tmp_path))
        assert r.status == "WARN"
        assert r.label == "Stale write temps"
        assert "tmpabcdefgh.tmp" in r.message
        assert r.fix
        assert stale.exists(), "doctor must not delete"

    def test_many_stale_temps_are_summarised(self, tmp_path):
        d = tmp_path / ".schist" / "tmp"
        d.mkdir(parents=True)
        for i in range(8):
            self._old(d / f"tmpabcdefg{i}.tmp")
        r = check_stale_atomic_temps(str(tmp_path))
        assert r.status == "WARN"
        assert "8 stale" in r.message and "and 3 more" in r.message
        assert str(tmp_path / ".schist" / "tmp") in r.message
        assert "cleanup-temps --writers-stopped" in r.fix

    def test_unreadable_staging_dir_warns_not_passes(self, tmp_path):
        (tmp_path / ".schist").mkdir()
        (tmp_path / ".schist" / "tmp").write_text("x")  # not a directory
        r = check_stale_atomic_temps(str(tmp_path))
        assert r.status == "WARN"
        assert "cannot read" in r.message and "Not a directory" in r.message

    def test_run_doctor_includes_the_check(self, tmp_path):
        labels = {r.label for r in run_doctor(str(tmp_path), None)}
        assert "Stale write temps" in labels


class TestHubWildcardWriters:
    """#529: a wildcard writer is no drift (#512) but must stay visible."""

    def _hub(self, tmp_path):
        import shutil
        if shutil.which("git") is None:
            pytest.skip("git not available")
        from types import SimpleNamespace
        from schist.sync import init_hub
        hub = tmp_path / "hub.git"
        init_hub(SimpleNamespace(name="v", participant=["alpha", "beta"]), str(hub))
        return hub

    def test_skip_without_hub_path(self):
        from schist.doctor import check_hub_wildcard_writers
        assert check_hub_wildcard_writers(None).status == "SKIP"

    def test_no_wildcard_writer(self, tmp_path):
        from schist.doctor import check_hub_wildcard_writers
        r = check_hub_wildcard_writers(str(self._hub(tmp_path)))
        assert r.status == "PASS"
        assert "no participant" in r.message

    def test_wildcard_writer_is_named_and_not_a_warn(self, tmp_path):
        from schist import hub_admin
        from schist.doctor import check_hub_acl_drift, check_hub_wildcard_writers
        hub = self._hub(tmp_path)

        def make_beta_wildcard(d):
            d["access"]["beta"]["write"] = ["*"]
            return True

        hub_admin.apply_mutation(hub, make_beta_wildcard, "m")
        r = check_hub_wildcard_writers(str(hub))
        assert r.status == "PASS"
        assert "beta" in r.message and "alpha" not in r.message
        # The drift check stays quiet about it, as #512 intends.
        assert check_hub_acl_drift(str(hub)).status == "PASS"

    def test_registered_in_run_doctor(self, tmp_path):
        from schist.doctor import run_doctor
        hub = self._hub(tmp_path)
        labels = [r.label for r in run_doctor(None, None, hub_path=str(hub))]
        assert "Hub wildcard writers" in labels


class TestHubNameCollisions:
    """#1028: the hook lets a pair already on the hub stay, so doctor names it."""

    def _hub(self, tmp_path, *paths):
        hub = tmp_path / "hub.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(hub)], check=True)
        stream = b"commit refs/heads/main\ncommitter t <t@example.com> 0 +0000\ndata 2\nc\n"
        for path in paths:
            stream += b"M 100644 inline " + path.encode() + b"\ndata 2\nx\n\n"
        subprocess.run(["git", "fast-import", "--quiet"], cwd=hub, input=stream, check=True)
        return str(hub)

    def test_pairs_are_named(self, tmp_path):
        from schist.doctor import check_hub_name_collisions
        r = check_hub_name_collisions(self._hub(
            tmp_path, "research/Report.md", "research/report.md", "Notes/a.md", "notes/b.md"))
        assert r.status == "WARN"
        assert "2 pair(s)" in r.message
        assert "research/Report.md and research/report.md" in r.message
        assert "Notes and notes" in r.message
        assert "rename one of that inner pair first" in r.fix

    def test_clean_hub_passes_and_is_registered(self, tmp_path):
        from schist.doctor import check_hub_name_collisions, run_doctor
        hub = self._hub(tmp_path, "research/a.md", "notes/a.md")
        assert check_hub_name_collisions(hub).status == "PASS"
        assert "Hub name collisions" in [r.label for r in run_doctor(None, None, hub_path=hub)]

    def test_skips_what_it_cannot_read(self, tmp_path):
        from schist.doctor import check_hub_name_collisions
        assert check_hub_name_collisions(None).status == "SKIP"
        empty = tmp_path / "empty.git"
        subprocess.run(["git", "init", "-q", "--bare", str(empty)], check=True)
        assert check_hub_name_collisions(str(empty)).status == "SKIP"       # unborn HEAD


class TestMcpServerPathResolution:
    """Which server file the connection-rule check reads for a configured
    command: a missing node script, a relative path, and npx package lists."""

    def _dist(self, root: Path, version: int) -> Path:
        dist = root / "pkg" / "dist"
        dist.mkdir(parents=True)
        (dist / "index.js").write_text("// stub\n")
        (dist / "markdown-parser.js").write_text(
            f"export const CONNECTIONS_RULE_VERSION = {version};\n")
        return dist

    def _config(self, tmp_path: Path, monkeypatch, entry: dict, npm_global=None) -> None:
        (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": {"schist": entry}}))
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        monkeypatch.setattr("schist.mcp_locate._npm_global_entry", lambda: npm_global)

    def test_node_does_not_skip_a_missing_script_for_a_later_argument(self, tmp_path, monkeypatch):
        """`node /missing.js <good>/dist/index.js` fails to start, so the
        later file must not make the check pass."""
        from schist.ingest import CONNECTIONS_RULE_VERSION
        from schist.doctor import check_mcp_connections_rule

        dist = self._dist(tmp_path, CONNECTIONS_RULE_VERSION)
        self._config(tmp_path, monkeypatch, {
            "command": "node",
            "args": [str(tmp_path / "missing" / "gone.js"), str(dist / "index.js")],
        })
        assert check_mcp_connections_rule(None).status == "WARN"

    def test_bun_and_tsx_still_find_the_script_after_a_subcommand(self, tmp_path, monkeypatch):
        from schist.ingest import CONNECTIONS_RULE_VERSION
        from schist.doctor import check_mcp_connections_rule

        dist = self._dist(tmp_path, CONNECTIONS_RULE_VERSION)
        for runner, sub in (("bun", "run"), ("tsx", "watch")):
            self._config(tmp_path, monkeypatch, {
                "command": runner, "args": [sub, str(dist / "index.js")]})
            assert check_mcp_connections_rule(None).status == "PASS", runner

    def test_relative_script_is_not_resolved_against_doctors_directory(self, tmp_path, monkeypatch):
        """`node dist/index.js` runs from the client's directory, which doctor
        does not know: a good checkout under doctor's cwd must not make it pass."""
        from schist.ingest import CONNECTIONS_RULE_VERSION
        from schist.doctor import check_mcp_connections_rule

        self._dist(tmp_path, CONNECTIONS_RULE_VERSION)
        monkeypatch.chdir(tmp_path / "pkg")
        self._config(tmp_path, monkeypatch, {"command": "node", "args": ["dist/index.js"]})
        r = check_mcp_connections_rule(None)
        assert r.status == "WARN", r.message
        assert "working directory" in r.message

    def test_relative_script_uses_the_entrys_cwd_field(self, tmp_path, monkeypatch):
        from schist.ingest import CONNECTIONS_RULE_VERSION
        from schist.doctor import check_mcp_connections_rule

        self._dist(tmp_path, CONNECTIONS_RULE_VERSION)
        self._config(tmp_path, monkeypatch, {
            "command": "node", "args": ["dist/index.js"], "cwd": str(tmp_path / "pkg")})
        assert check_mcp_connections_rule(None).status == "PASS"

    @pytest.mark.parametrize("args", [
        ["-p", "@schist/mcp-server", "-p", "evil", "bin"],
        ["--package=@schist/mcp-server", "evil-bin"],
        ["-p", "@schist/mcp-server", "evil-bin"],
    ])
    def test_npx_needs_every_package_and_the_binary_to_be_schists(self, tmp_path, monkeypatch, args):
        """npx runs the named binary from the listed packages: another
        package, or another binary, is not the schist server, so the npm
        global install says nothing about it."""
        from schist.ingest import CONNECTIONS_RULE_VERSION
        from schist.doctor import check_mcp_connections_rule

        dist = self._dist(tmp_path, CONNECTIONS_RULE_VERSION)
        self._config(tmp_path, monkeypatch, {"command": "npx", "args": args},
                     npm_global=dist / "index.js")
        assert check_mcp_connections_rule(None).status == "WARN"

    @pytest.mark.parametrize("args", [
        ["@schist/mcp-server"],
        ["-y", "@schist/mcp-server"],
        ["--package=@schist/mcp-server", "schist-mcp"],
        ["--package=@schist/mcp-server", "schist-mcp-server"],
        ["-p", "@schist/mcp-server", "schist-memory"],
    ])
    def test_npx_of_the_schist_package_is_never_read_from_the_global_install(self, tmp_path, monkeypatch, args):
        from schist.ingest import CONNECTIONS_RULE_VERSION
        from schist.doctor import check_mcp_connections_rule

        dist = self._dist(tmp_path, CONNECTIONS_RULE_VERSION)
        self._config(tmp_path, monkeypatch, {"command": "npx", "args": args},
                     npm_global=dist / "index.js")
        assert check_mcp_connections_rule(None).status == "WARN"

    def test_ts_node_does_not_skip_a_missing_script_for_a_later_argument(self, tmp_path, monkeypatch):
        from schist.ingest import CONNECTIONS_RULE_VERSION
        from schist.doctor import check_mcp_connections_rule

        dist = self._dist(tmp_path, CONNECTIONS_RULE_VERSION)
        self._config(tmp_path, monkeypatch, {
            "command": "ts-node",
            "args": [str(tmp_path / "missing" / "gone.ts"), str(dist / "index.js")],
        })
        assert check_mcp_connections_rule(None).status == "WARN"


class TestDoctorReadsVaultFilesAsUtf8:
    """Files doctor reads are UTF-8 whatever the locale codec is, and a file
    that really is not UTF-8 is reported as such."""

    _VAULT_YAML = (
        "vault_version: 1\nname: test\nscope_convention: flat\n"
        "participants:\n  - name: orcd\n    type: spoke\n    default_scope: global\n"
        "access:\n  orcd:\n    read: ['*']\n    write: [notes, papers]\n"
    )

    def _spoke(self, tmp_path: Path, schist_yaml: bytes) -> Path:
        (tmp_path / "schist.yaml").write_bytes(schist_yaml)
        (tmp_path / "vault.yaml").write_text(self._VAULT_YAML, encoding="utf-8")
        (tmp_path / ".schist").mkdir()
        (tmp_path / ".schist" / "spoke.yaml").write_text(
            "hub: file:///fake\nidentity: orcd\nscope: global\n", encoding="utf-8")
        return tmp_path

    def test_root_gitignore_with_non_ascii_text_passes_under_an_ascii_locale(
        self, tmp_path, run_in_ascii_locale
    ):
        (tmp_path / ".git").mkdir()
        (tmp_path / ".gitignore").write_bytes(
            ".schist/\n# café\n".encode("utf-8"))
        out = run_in_ascii_locale(
            "import sys; from schist.doctor import check_root_gitignore; "
            "r = check_root_gitignore(sys.argv[1]); print(r.status)",
            str(tmp_path),
        )
        assert out.returncode == 0, out.stderr
        assert out.stdout.strip() == "PASS"

    def test_spoke_drift_check_reads_a_utf8_schist_yaml_under_an_ascii_locale(
        self, tmp_path, run_in_ascii_locale
    ):
        self._spoke(tmp_path, (
            "name: François\ndirectories:\n  notes: notes/\n  papers: papers/\n"
        ).encode("utf-8"))
        out = run_in_ascii_locale(
            "import sys; from schist.doctor import check_spoke_acl_drift; "
            "r = check_spoke_acl_drift(sys.argv[1]); print(r.status)",
            str(tmp_path),
        )
        assert out.returncode == 0, out.stderr
        assert out.stdout.strip() == "PASS"

    def test_spoke_drift_check_says_a_latin1_schist_yaml_is_not_utf8(self, tmp_path):
        self._spoke(tmp_path, b"name: Fran\xe7ois\ndirectories:\n  notes: notes/\n")
        r = check_spoke_acl_drift(str(tmp_path))
        assert r.status == "SKIP"
        assert "not UTF-8" in r.message


class TestPaperCitationMetadata:
    """#504: papers/ notes whose citation metadata the index cannot see."""

    BLOCK = (
        "## Citation-grade metadata\n\n```yaml\n"
        "doi: 10.1000/x\nbibtex_key: smith2020\n```\n"
    )

    def _note(self, vault, name, front, body="text\n"):
        p = vault / "papers" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        fm = f"---\n{front}---\n" if front is not None else ""
        p.write_text(fm + body, encoding="utf-8")

    def test_skip_without_vault_or_papers_dir(self, tmp_path):
        from schist.doctor import check_paper_citation_metadata
        assert check_paper_citation_metadata(None).status == "SKIP"
        assert check_paper_citation_metadata(str(tmp_path)).status == "SKIP"

    def test_body_block_without_frontmatter_ids_warns(self, tmp_path):
        from schist.doctor import check_paper_citation_metadata
        self._note(tmp_path, "a.md", "title: A\nyear: 2020\n", self.BLOCK)
        r = check_paper_citation_metadata(str(tmp_path))
        assert r.status == "WARN"
        assert "papers/a.md" in r.message
        assert "frontmatter" in (r.fix or "")

    def test_frontmatter_doi_passes_even_with_body_block(self, tmp_path):
        from schist.doctor import check_paper_citation_metadata
        self._note(tmp_path, "a.md", "doi: 10.1000/x\n", self.BLOCK)
        assert check_paper_citation_metadata(str(tmp_path)).status == "PASS"

    def test_unrelated_yaml_block_is_not_flagged(self, tmp_path):
        from schist.doctor import check_paper_citation_metadata
        self._note(tmp_path, "a.md", "year: 2020\n",
                   "```yaml\nname: x\n```\n")
        assert check_paper_citation_metadata(str(tmp_path)).status == "PASS"

    def test_bare_stub_is_listed_without_warning(self, tmp_path):
        from schist.doctor import check_paper_citation_metadata
        self._note(tmp_path, "stub.md", "title: only a title\n")
        self._note(tmp_path, "ok.md", "doi: 10.1000/x\n")
        r = check_paper_citation_metadata(str(tmp_path))
        assert r.status == "PASS"
        assert "papers/stub.md" in r.message
        assert "papers/ok.md" not in r.message

    def test_note_without_frontmatter_is_bare(self, tmp_path):
        from schist.doctor import check_paper_citation_metadata
        self._note(tmp_path, "nofm.md", None, "just text\n")
        r = check_paper_citation_metadata(str(tmp_path))
        assert r.status == "PASS" and "papers/nofm.md" in r.message

    def test_long_lists_are_capped(self, tmp_path):
        from schist.doctor import check_paper_citation_metadata
        for i in range(13):
            self._note(tmp_path, f"s{i:02}.md", "title: t\n")
        r = check_paper_citation_metadata(str(tmp_path))
        assert "13 note(s)" in r.message and "and 3 more" in r.message

    def test_registered_in_run_doctor(self, tmp_path):
        from schist.doctor import run_doctor
        labels = [r.label for r in run_doctor(str(tmp_path), None)]
        assert "Paper citation metadata" in labels

    def test_note_ids_are_escaped(self, tmp_path):
        from schist.doctor import check_paper_citation_metadata
        self._note(tmp_path, "esc\x1b[31mX.md", "title: t\n")
        self._note(tmp_path, "w\x1b[31m.md", "year: 2020\n", self.BLOCK)
        r = check_paper_citation_metadata(str(tmp_path))
        assert "\x1b" not in r.message and "\\x1b" in r.message

    def test_readme_is_not_a_paper_note(self, tmp_path):
        from schist.doctor import check_paper_citation_metadata
        self._note(tmp_path, "README.md", None, "about this folder\n")
        self._note(tmp_path, "ok.md", "doi: 10.1000/x\n")
        r = check_paper_citation_metadata(str(tmp_path))
        assert r.status == "PASS" and "README" not in r.message

    def test_symlink_outside_the_vault_is_not_read(self, tmp_path):
        from schist.doctor import check_paper_citation_metadata
        vault = tmp_path / "vault"
        outside = tmp_path / "outside.md"
        outside.write_text("---\nyear: 2020\n---\n" + self.BLOCK)
        (vault / "papers").mkdir(parents=True)
        (vault / "papers" / "leak.md").symlink_to(outside)
        r = check_paper_citation_metadata(str(vault))
        assert r.status == "PASS" and "leak" not in r.message

    def test_yaml_block_inside_an_outer_fence_is_not_flagged(self, tmp_path):
        from schist.doctor import check_paper_citation_metadata
        body = "````markdown\n```yaml\ndoi: 10.1000/x\n```\n````\n"
        self._note(tmp_path, "a.md", "year: 2020\n", body)
        assert check_paper_citation_metadata(str(tmp_path)).status == "PASS"

    def test_block_with_yaml_alias_is_skipped(self, tmp_path):
        from schist.doctor import check_paper_citation_metadata
        body = "```yaml\nidentifier: &id 10.1000/x\ndoi: *id\n```\n"
        self._note(tmp_path, "alias.md", "year: 2020\n", body)
        assert check_paper_citation_metadata(str(tmp_path)).status == "PASS"

    def test_papers_excluded_from_ingest_is_skipped(self, tmp_path):
        from schist.doctor import check_paper_citation_metadata
        self._note(tmp_path, "a.md", "year: 2020\n", self.BLOCK)
        (tmp_path / "schist.yaml").write_text("directories: [notes]\n")
        assert check_paper_citation_metadata(str(tmp_path)).status == "SKIP"

    def test_nested_papers_outside_root_is_not_reported(self, tmp_path):
        from schist.doctor import check_paper_citation_metadata
        self._note(tmp_path / "notes", "nested.md", "year: 2020\n", self.BLOCK)
        self._note(tmp_path, "ok.md", "doi: 10.1000/x\n")
        result = check_paper_citation_metadata(str(tmp_path))
        assert result.status == "PASS"
        assert "1 papers/ note(s) scanned" in result.message

    def test_oversized_note_is_skipped(self, tmp_path):
        from schist.doctor import check_paper_citation_metadata
        self._note(tmp_path, "big.md", "year: 2020\n", "x" * (3 << 20))
        r = check_paper_citation_metadata(str(tmp_path))
        assert "unreadable" in r.message and "papers/big.md" in r.message

    def test_a_capitalized_papers_directory_is_checked(self, tmp_path):
        from schist.doctor import check_paper_citation_metadata
        p = tmp_path / "Papers" / "a.md"
        p.parent.mkdir()
        p.write_text("---\nyear: 2020\n---\n" + self.BLOCK, encoding="utf-8")
        r = check_paper_citation_metadata(str(tmp_path))
        assert r.status == "WARN", r.message
        assert "Papers/a.md" in r.message

    def test_unreadable_notes_are_named_up_to_a_cap(self, tmp_path):
        from schist.doctor import check_paper_citation_metadata
        for i in range(12):
            p = tmp_path / "papers" / f"bad{i:02d}.md"
            p.parent.mkdir(exist_ok=True)
            p.write_bytes(b"---\nyear: 2020\n---\n\xff\xfe\n")
        r = check_paper_citation_metadata(str(tmp_path))
        assert "12 unreadable note(s) skipped" in r.message
        assert "papers/bad00.md" in r.message and "(and 2 more)" in r.message
        assert "papers/bad11.md" not in r.message

    @pytest.mark.parametrize("block", [
        "DOI: 10.1000/x\n", "Bibtex_Key: smith2020\n"])
    def test_body_key_names_are_matched_case_insensitively(self, tmp_path, block):
        from schist.doctor import check_paper_citation_metadata
        self._note(tmp_path, "a.md", "year: 2020\n", f"```yaml\n{block}```\n")
        assert check_paper_citation_metadata(str(tmp_path)).status == "WARN"

    def test_a_nested_body_key_is_not_matched(self, tmp_path):
        from schist.doctor import check_paper_citation_metadata
        self._note(tmp_path, "a.md", "year: 2020\n",
                   "```yaml\ncitation:\n  doi: 10.1000/x\n```\n")
        assert check_paper_citation_metadata(str(tmp_path)).status == "PASS"

    def test_case_variant_directories_report_each_note_once(self, tmp_path):
        from schist.doctor import check_paper_citation_metadata
        real = tmp_path / "Papers"
        real.mkdir()
        if (tmp_path / "papers").exists():
            pytest.skip("case-insensitive filesystem")
        (tmp_path / "papers").mkdir()
        (real / "a.md").write_text("---\nyear: 2020\n---\n" + self.BLOCK, encoding="utf-8")
        (tmp_path / "papers" / "b.md").write_text(
            "---\nyear: 2020\n---\n" + self.BLOCK, encoding="utf-8")
        (tmp_path / "PAPERS").symlink_to(real)
        r = check_paper_citation_metadata(str(tmp_path))
        assert r.status == "WARN", r.message
        assert r.message.count("a.md") == 1 and r.message.count("b.md") == 1
        assert "PAPERS/" not in r.message
        assert r.message.startswith("2 note(s)")
