# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for `schist init` standalone mode and the unified init dispatch."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest


def _has_git() -> bool:
    return shutil.which("git") is not None


pytestmark = pytest.mark.skipif(not _has_git(), reason="git not available")


REPO_ROOT = Path(__file__).resolve().parents[2]


def _args(**kwargs) -> SimpleNamespace:
    """Build an argparse-like args namespace with standalone-init defaults."""
    defaults = {
        "path": None,
        "name": None,
        "identity": None,
        "spoke": False,
        "hub": None,
        "hub_path": None,
        "scope": None,
        "participant": None,
        "vault": None,
        "db": None,
        "print_mcp_config": False,
        "mcp_format": "claude",
        "mcp_server_path": None,
    }
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


class TestInitStandalone:
    def test_creates_vault_at_explicit_path(self, tmp_path):
        from schist.sync import init_standalone

        target = tmp_path / "my-vault"
        init_standalone(_args(path=str(target), name="my-vault", identity="local"))

        assert (target / "vault.yaml").is_file()
        assert (target / ".git").is_dir()
        assert (target / "notes" / ".gitkeep").is_file()
        assert (target / "concepts" / ".gitkeep").is_file()
        assert (target / "papers" / ".gitkeep").is_file()
        assert (target / ".gitignore").read_text() == ".schist/\n"

    def test_defaults_path_to_cwd(self, tmp_path, monkeypatch):
        from schist.sync import init_standalone

        cwd = tmp_path / "workdir"
        cwd.mkdir()
        monkeypatch.chdir(cwd)
        init_standalone(_args())

        assert (cwd / "vault.yaml").is_file()
        assert (cwd / ".git").is_dir()

    def test_defaults_name_from_dir(self, tmp_path):
        import yaml
        from schist.sync import init_standalone

        target = tmp_path / "alpha-vault"
        init_standalone(_args(path=str(target)))

        data = yaml.safe_load((target / "vault.yaml").read_text())
        assert data["name"] == "alpha-vault"

    def test_defaults_identity_to_local(self, tmp_path):
        import yaml
        from schist.sync import init_standalone

        target = tmp_path / "v"
        init_standalone(_args(path=str(target)))

        data = yaml.safe_load((target / "vault.yaml").read_text())
        assert data["participants"][0]["name"] == "local"
        assert "local" in data["access"]

    def test_rejects_invalid_identity_format(self, tmp_path, capsys):
        from schist.sync import init_standalone

        target = tmp_path / "v"
        with pytest.raises(SystemExit):
            init_standalone(_args(path=str(target), identity="Not_Valid"))
        err = capsys.readouterr().err
        assert "--identity" in err
        assert "^[a-z][a-z0-9-]*$" in err
        assert not target.exists()

    def test_rejects_nonempty_target(self, tmp_path, capsys):
        from schist.sync import init_standalone

        target = tmp_path / "existing"
        target.mkdir()
        (target / "file").write_text("already here")
        with pytest.raises(SystemExit):
            init_standalone(_args(path=str(target)))
        assert "already exists and is not empty" in capsys.readouterr().err

    def test_allows_empty_target_dir(self, tmp_path):
        from schist.sync import init_standalone

        target = tmp_path / "empty-target"
        target.mkdir()
        init_standalone(_args(path=str(target)))
        assert (target / "vault.yaml").is_file()

    def test_creates_intermediate_dirs(self, tmp_path):
        from schist.sync import init_standalone

        target = tmp_path / "a" / "b" / "c" / "vault"
        init_standalone(_args(path=str(target)))
        assert (target / "vault.yaml").is_file()

    def test_seed_vault_yaml_parses_and_validates(self, tmp_path):
        from schist.acl import parse_vault_yaml
        from schist.sync import init_standalone

        target = tmp_path / "v"
        init_standalone(_args(path=str(target), name="v", identity="yibei"))

        acl = parse_vault_yaml(target / "vault.yaml")
        assert acl.name == "v"
        assert acl.vault_version == 1
        assert {p.name for p in acl.participants} == {"yibei"}
        assert acl.can_write("yibei", "notes")
        assert acl.can_write("yibei", "concepts/x")
        assert acl.can_read("yibei", "papers")

    def test_directory_scaffold_committed_with_gitkeeps(self, tmp_path):
        from schist.sync import init_standalone

        target = tmp_path / "v"
        init_standalone(_args(path=str(target)))

        result = subprocess.run(
            ["git", "ls-tree", "-r", "--name-only", "main"],
            cwd=target, capture_output=True, text=True, check=True,
        )
        tracked = set(result.stdout.splitlines())
        assert ".gitignore" in tracked
        assert "vault.yaml" in tracked
        assert "notes/.gitkeep" in tracked
        assert "concepts/.gitkeep" in tracked
        assert "papers/.gitkeep" in tracked

    def test_hooks_installed_and_executable(self, tmp_path):
        from schist.sync import init_standalone

        target = tmp_path / "v"
        init_standalone(_args(path=str(target)))

        post = target / ".git" / "hooks" / "post-commit"
        pre = target / ".git" / "hooks" / "pre-commit"
        assert post.is_file() and os.access(post, os.X_OK)
        assert pre.is_file() and os.access(pre, os.X_OK)
        assert post.read_text().startswith("#!/bin/sh")
        assert "schist post-commit hook" in post.read_text()
        assert "schist pre-commit hook" in pre.read_text()

    def test_hooks_not_committed(self, tmp_path):
        """Hooks live in .git/hooks/ (untracked by git by design)."""
        from schist.sync import init_standalone

        target = tmp_path / "v"
        init_standalone(_args(path=str(target)))

        result = subprocess.run(
            ["git", "ls-tree", "-r", "--name-only", "main"],
            cwd=target, capture_output=True, text=True, check=True,
        )
        tracked = result.stdout.splitlines()
        assert not any("hooks/" in f for f in tracked)

    def test_vault_yaml_roundtrip(self, tmp_path):
        import yaml
        from schist.sync import init_standalone

        target = tmp_path / "v"
        init_standalone(_args(path=str(target), name="roundtrip", identity="local"))

        data = yaml.safe_load((target / "vault.yaml").read_text())
        assert data["vault_version"] == 1
        assert data["name"] == "roundtrip"
        assert data["scope_convention"] == "flat"
        # Refactor invariant: standalone seeds must never emit per-spoke
        # subdirectory `default_scope`. See spec 2026-05-24-flatten-spoke-dirs.
        assert "research/" not in (data["participants"][0].get("default_scope") or "")
        assert data["access"]["local"] == {"read": ["*"], "write": ["*"]}

    def test_initial_commit_on_main_branch(self, tmp_path):
        from schist.sync import init_standalone

        target = tmp_path / "v"
        init_standalone(_args(path=str(target), name="v"))

        branch = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=target, capture_output=True, text=True, check=True,
        ).stdout.strip()
        assert branch == "main"

        msg = subprocess.run(
            ["git", "log", "-1", "--format=%s"],
            cwd=target, capture_output=True, text=True, check=True,
        ).stdout.strip()
        assert msg == "init: scaffold standalone vault v"

    def test_custom_identity_produces_correct_acl(self, tmp_path):
        from schist.acl import parse_vault_yaml
        from schist.sync import init_standalone

        target = tmp_path / "v"
        init_standalone(_args(path=str(target), identity="yibei"))
        acl = parse_vault_yaml(target / "vault.yaml")
        assert acl.can_write("yibei", "any/scope/here")
        assert not acl.can_write("someone-else", "any")

    def test_rollback_on_git_init_failure(self, tmp_path, monkeypatch, capsys):
        """If git init fails, staging dir cleaned up and target untouched."""
        from schist import sync as sync_mod

        target = tmp_path / "v"
        real_run = sync_mod.subprocess.run

        def fake_run(cmd, *a, **kw):
            if "init" in cmd and "--initial-branch=main" in cmd:
                return type("R", (), {
                    "returncode": 1, "stdout": "", "stderr": "simulated init failure",
                })()
            return real_run(cmd, *a, **kw)

        monkeypatch.setattr(sync_mod.subprocess, "run", fake_run)

        with pytest.raises(SystemExit):
            sync_mod.init_standalone(_args(path=str(target)))

        assert not target.exists()
        leftover = list(tmp_path.glob(".v.init-*"))
        assert not leftover, f"staging dir not cleaned: {leftover}"
        assert "simulated init failure" in capsys.readouterr().err

    def test_rollback_on_commit_failure(self, tmp_path, monkeypatch):
        """If the seed commit fails, staging cleaned up and target untouched."""
        from schist import sync as sync_mod

        target = tmp_path / "v"
        real_run = sync_mod.subprocess.run

        def fake_run(cmd, *a, **kw):
            if "commit" in cmd:
                return type("R", (), {
                    "returncode": 1, "stdout": "", "stderr": "simulated commit failure",
                })()
            return real_run(cmd, *a, **kw)

        monkeypatch.setattr(sync_mod.subprocess, "run", fake_run)

        with pytest.raises(SystemExit):
            sync_mod.init_standalone(_args(path=str(target)))

        assert not target.exists()
        assert not list(tmp_path.glob(".v.init-*"))

    def test_rejects_unwritable_parent_cleanly(self, tmp_path, monkeypatch, capsys):
        """PermissionError from staging.mkdir() surfaces as a clean error line,
        not a traceback. Regression test for the OSError-escapes-handler bug
        where `except _InitError` let filesystem errors propagate untouched.
        """
        from schist import sync as sync_mod

        target = tmp_path / "unwritable-parent" / "v"
        real_mkdir = Path.mkdir

        def fake_mkdir(self, *args, **kwargs):
            # Fire only for the staging dir; let target.parent.mkdir succeed.
            if ".v.init-" in self.name:
                raise PermissionError(13, "Permission denied", str(self))
            return real_mkdir(self, *args, **kwargs)

        monkeypatch.setattr(Path, "mkdir", fake_mkdir)

        with pytest.raises(SystemExit):
            sync_mod.init_standalone(_args(path=str(target)))

        err = capsys.readouterr().err
        assert err.startswith("Error: "), f"expected clean error line, got: {err!r}"
        assert "Permission denied" in err
        assert not target.exists()

    def test_renames_over_empty_target(self, tmp_path):
        """If the target exists but is empty, init still succeeds (atomic rename)."""
        from schist.sync import init_standalone

        target = tmp_path / "empty"
        target.mkdir()
        init_standalone(_args(path=str(target)))
        assert (target / "vault.yaml").is_file()

    def test_final_install_race_cleans_staging(self, tmp_path, monkeypatch, capsys):
        """If target becomes non-empty after the pre-check, report cleanly and
        remove the completed staging tree instead of leaving retry debris."""
        from schist import sync as sync_mod

        target = tmp_path / "v"

        def fake_build(staging, vault_data, name):
            staging.mkdir(parents=True)
            (staging / "vault.yaml").write_text("name: staged\n")
            target.mkdir()
            (target / "intruder").write_text("raced\n")

        monkeypatch.setattr(sync_mod, "_build_standalone_in_staging", fake_build)

        with pytest.raises(SystemExit):
            sync_mod.init_standalone(_args(path=str(target)))

        err = capsys.readouterr().err
        assert "failed to install vault" in err
        assert not list(tmp_path.glob(".v.init-*"))
        assert (target / "intruder").read_text() == "raced\n"

    def test_post_commit_constant_matches_disk(self):
        """Drift guard — in-memory POST_COMMIT_HOOK must equal the on-disk copy."""
        from schist.sync import POST_COMMIT_HOOK

        disk = (REPO_ROOT / "hooks" / "post-commit").read_text()
        assert POST_COMMIT_HOOK == disk, (
            "POST_COMMIT_HOOK in sync.py has drifted from hooks/post-commit. "
            "Update the constant so standalone-init-installed hooks match the "
            "repo reference."
        )

    def test_pre_commit_constant_matches_disk(self):
        """Drift guard — in-memory PRE_COMMIT_HOOK must equal the on-disk copy."""
        from schist.sync import PRE_COMMIT_HOOK

        disk = (REPO_ROOT / "hooks" / "pre-commit").read_text()
        assert PRE_COMMIT_HOOK == disk, (
            "PRE_COMMIT_HOOK in sync.py has drifted from hooks/pre-commit. "
            "Update the constant so standalone-init-installed hooks match the "
            "repo reference."
        )

    def _run_pre_commit(self, tmp_path, file_contents):
        """Helper: init a git repo, stage a file with file_contents, run the
        installed pre-commit hook directly, return the CompletedProcess."""
        from schist.sync import init_standalone

        target = tmp_path / "v"
        init_standalone(_args(path=str(target)))

        note = target / "notes" / "case.md"
        note.write_text(file_contents)
        subprocess.run(["git", "add", "notes/case.md"], cwd=target, check=True)

        hook = target / ".git" / "hooks" / "pre-commit"
        return subprocess.run(
            [str(hook)], cwd=target, capture_output=True, text=True,
        )

    def test_pre_commit_does_not_match_sk_substrings(self, tmp_path):
        """Issue #48: 'sk-' inside ordinary words must not trigger the hook.

        Real prefix `sk-` is preceded by a non-alpha char (whitespace, =, ")
        and followed by 20+ key-shaped chars. Words like 'Task-specific',
        'risky-foo', 'disk-cache' contain 'sk-' but with too few trailing
        key-shaped chars to look like an actual key.
        """
        contents = (
            "# Notes\n\n"
            "This is a Task-specific approach. risky-foo and disk-cache work.\n"
            "Also flask-app, mask-rcnn, ask-me, brisk-walk.\n"
        )
        result = self._run_pre_commit(tmp_path, contents)
        assert result.returncode == 0, (
            f"False positive on common 'sk-' substrings:\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )

    def test_pre_commit_blocks_real_looking_keys(self, tmp_path):
        """The hook still blocks lines that look like real API keys."""
        contents = (
            "# Notes\n\n"
            "Anthropic key: sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWxYz1234567890\n"
        )
        result = self._run_pre_commit(tmp_path, contents)
        assert result.returncode == 1, (
            f"False negative — real-looking key was not blocked:\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )
        assert "Potential secret detected" in result.stdout

    def test_pre_commit_blocks_github_pat(self, tmp_path):
        contents = "token = ghp_abcdefghijklmnop1234567890ABCDEFGH\n"
        result = self._run_pre_commit(tmp_path, contents)
        assert result.returncode == 1

    def test_pre_commit_blocks_aws_access_key(self, tmp_path):
        contents = "AKIAIOSFODNN7EXAMPLE\n"
        result = self._run_pre_commit(tmp_path, contents)
        assert result.returncode == 1


class TestDispatchInit:
    """Conflict matrix for `schist init` across all three modes."""

    def test_hub_path_and_spoke_rejected(self, tmp_path, capsys):
        from schist.sync import _dispatch_init

        args = _args(hub_path=str(tmp_path / "hub.git"), spoke=True)
        with pytest.raises(SystemExit):
            _dispatch_init(args)
        assert "mutually exclusive" in capsys.readouterr().err

    def test_hub_path_and_hub_url_rejected(self, tmp_path, capsys):
        from schist.sync import _dispatch_init

        args = _args(hub_path=str(tmp_path / "hub.git"), hub="git@host:r.git")
        with pytest.raises(SystemExit):
            _dispatch_init(args)
        err = capsys.readouterr().err
        assert "--hub-path and --hub" in err

    def test_hub_url_without_spoke_rejected(self, capsys):
        """Pre-existing bug fix: `--hub URL` without `--spoke` would silently
        fall through and drop the URL. Now rejected up front."""
        from schist.sync import _dispatch_init

        args = _args(hub="git@host:r.git")
        with pytest.raises(SystemExit):
            _dispatch_init(args)
        assert "--hub requires --spoke" in capsys.readouterr().err

    def test_positional_path_with_hub_path_rejected(self, tmp_path, capsys):
        from schist.sync import _dispatch_init

        args = _args(path=str(tmp_path / "v"), hub_path=str(tmp_path / "hub.git"))
        with pytest.raises(SystemExit):
            _dispatch_init(args)
        assert "positional <path>" in capsys.readouterr().err

    def test_positional_path_with_spoke_rejected(self, tmp_path, capsys):
        from schist.sync import _dispatch_init

        args = _args(path=str(tmp_path / "v"), spoke=True, hub="git@host:r.git")
        with pytest.raises(SystemExit):
            _dispatch_init(args)
        assert "positional <path>" in capsys.readouterr().err

    def test_standalone_routes_to_init_standalone(self, tmp_path):
        from schist.sync import _dispatch_init

        target = tmp_path / "v"
        _dispatch_init(_args(path=str(target)))
        assert (target / "vault.yaml").is_file()

    def test_hub_mode_routes_to_init_hub(self, monkeypatch, tmp_path):
        """--hub-path routes to init_hub with the path forwarded."""
        from schist import sync as sync_mod

        called: dict = {}

        def fake_init_hub(args, hub_path):
            called["args"] = args
            called["hub_path"] = hub_path

        monkeypatch.setattr(sync_mod, "init_hub", fake_init_hub)
        sync_mod._dispatch_init(
            _args(hub_path=str(tmp_path / "hub.git"), name="v", participant=["a"])
        )
        assert called["hub_path"] == str(tmp_path / "hub.git")

    def test_spoke_mode_routes_to_init_spoke(self, monkeypatch):
        """--spoke routes to init_spoke with vault_path derived from --hub URL.

        Uses an HTTP-style URL so `os.path.basename(...).removesuffix('.git')`
        produces a clean 'foo'. SSH-style `git@host:foo.git` derivation is a
        pre-existing quirk of the inherited logic (colons aren't path
        separators) — out of scope for this PR.
        """
        from schist import sync as sync_mod

        called: dict = {}

        def fake_init_spoke(args, vault_path, db_path):
            called["args"] = args
            called["vault_path"] = vault_path
            called["db_path"] = db_path

        monkeypatch.setattr(sync_mod, "init_spoke", fake_init_spoke)
        sync_mod._dispatch_init(
            _args(spoke=True, hub="https://example.com/foo.git", scope="notes", identity="a")
        )
        assert called["vault_path"] == "foo"
        assert called["db_path"] == os.path.join("foo", ".schist", "schist.db")


def _fake_bin(directory: Path, name: str) -> str:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return str(path)


def _client_file(out: str, fmt: str, home: Path) -> Path:
    """Save the printed JSON where that client reads it, as a user would."""
    if fmt == "cursor":
        path, text = home / ".cursor" / "mcp.json", out[out.index("{"):]
    else:
        lines = [line[2:] for line in out.splitlines() if line.startswith("# ")]
        text = "\n".join(lines[lines.index("{"):])
        path = (home / ".claude.json" if fmt == "claude"
                else home / ".config" / "opencode" / "opencode.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


class TestPrintMcpConfigPaths:
    """The printed config names absolute paths that doctor accepts (#946)."""

    @pytest.fixture
    def host(self, tmp_path, monkeypatch):
        home = tmp_path / "home dir"
        tools = home / ".local" / "bin"
        node = _fake_bin(tmp_path / "node bin", "node")
        _fake_bin(tools, "schist")
        _fake_bin(tools, "schist-ingest")
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("PATH", f"{Path(node).parent}{os.pathsep}{tools}")
        for var in ("SCHIST_BIN", "SCHIST_INGEST_BIN", "SCHIST_MEMORY_DB",
                    "SCHIST_IDENTITY", "SCHIST_VAULT_PATH", "XDG_CONFIG_HOME",
                    "CLAUDE_CONFIG_DIR"):
            monkeypatch.delenv(var, raising=False)
        entry = tmp_path / "server dir" / "index.js"
        entry.parent.mkdir()
        entry.write_text("// fake")
        vault = tmp_path / "my vault"
        vault.mkdir()
        return SimpleNamespace(home=home, tools=tools, node=node,
                               entry=str(entry), vault=str(vault))

    def _print(self, host, capsys, fmt="claude", **kwargs):
        from schist.sync import _dispatch_init

        _dispatch_init(_args(
            print_mcp_config=True, mcp_format=fmt, vault=host.vault,
            identity="laptop", mcp_server_path=host.entry, **kwargs))
        return capsys.readouterr()

    @pytest.mark.parametrize("fmt", ["claude", "cursor", "opencode"])
    def test_doctor_accepts_the_printed_config(self, host, capsys, monkeypatch, fmt):
        from schist import doctor

        monkeypatch.setattr(doctor, "_auto_detect_mcp_path", lambda: host.entry)
        printed = self._print(host, capsys, fmt)
        assert printed.err == ""
        _client_file(printed.out, fmt, host.home)

        assert doctor.check_mcp_config(host.vault).status == "PASS"
        spawn = doctor.check_mcp_cli_spawn(host.vault)
        assert spawn.status == "PASS", spawn.message
        memory = doctor.check_memory_db_path(host.vault)
        assert memory.status == "PASS" and "do not pin" not in memory.message
        [(_, _, entry)] = doctor._discover_mcp_schist_entries(host.vault)
        assert entry["command"] == host.node

    @pytest.mark.parametrize("fmt", ["claude", "opencode"])
    def test_command_survives_the_shell(self, host, capsys, fmt):
        out = self._print(host, capsys, fmt, agent_id="second-client").out
        command = next(line for line in out.splitlines() if " mcp add " in line)
        words = shlex.split(command)
        assert words[words.index("--") + 1:] == [host.node, host.entry]
        assert f"SCHIST_BIN={host.tools / 'schist'}" in words
        assert "SCHIST_AGENT_ID=second-client" in words
        assert "SCHIST_IDENTITY=laptop" in words

    def test_unresolved_paths_are_left_out_with_a_warning(
            self, host, capsys, monkeypatch, tmp_path):
        for name in ("schist", "schist-ingest"):
            (host.tools / name).unlink()
        monkeypatch.setenv("PATH", str(tmp_path / "empty"))
        legacy = host.home / ".openclaw" / "memory" / "agent-state.db"
        legacy.parent.mkdir(parents=True)
        legacy.write_text("")

        printed = self._print(host, capsys, "cursor")

        config = json.loads(printed.out[printed.out.index("{"):])["mcpServers"]["schist"]
        assert config["command"] == "node"
        assert sorted(config["env"]) == [
            "SCHIST_AGENT_ID", "SCHIST_IDENTITY", "SCHIST_VAULT_PATH"]
        for name in ("SCHIST_BIN", "SCHIST_INGEST_BIN", "SCHIST_MEMORY_DB", "`node`"):
            assert name in printed.err

    @pytest.mark.parametrize("bucket", ["archive-v0", "builds-v0", "environments-v2"])
    def test_a_path_in_a_uv_cache_is_not_printed(
            self, host, capsys, monkeypatch, tmp_path, bucket):
        # A UV_CACHE_DIR with no `.cache/uv` in it, as on a cluster.
        env_bin = tmp_path / "scratch" / "uvcache" / bucket / "x1" / "bin"
        for name in ("schist", "schist-ingest", "node"):
            _fake_bin(env_bin, name)
        # A link into the cache is as short-lived as its target.
        (host.tools / "schist").unlink()
        (host.tools / "schist").symlink_to(env_bin / "schist")
        (host.tools / "schist-ingest").unlink()
        monkeypatch.setenv("PATH", str(env_bin))
        monkeypatch.setenv("SCHIST_INGEST_BIN", str(env_bin / "schist-ingest"))

        printed = self._print(host, capsys, "cursor")

        assert bucket not in printed.out
        for name in ("SCHIST_BIN", "SCHIST_INGEST_BIN", "`node`"):
            assert name in printed.err

    @pytest.mark.parametrize("found, kept", [
        ("/scratch/me/uvcache/builds-v0/.tmp1/bin/schist", False),
        ("/scratch/me/uvcache/archive-v0/abc/bin/schist", False),
        ("/scratch/me/uvcache/environments-v2/s-1/bin/schist", False),
        ("/opt/tools/bin/schist", True),
    ])
    def test_cli_found_on_path(self, host, monkeypatch, found, kept):
        # Not under tmp_path: a `tmp` directory in the path is left out anyway.
        from schist.doctor import _stable_cli_path

        (host.tools / "schist").unlink()
        monkeypatch.setattr("shutil.which", lambda name, path=None: found)

        assert _stable_cli_path("schist") == (found if kept else None)

    def test_agent_id_flag_reaches_the_config(self, host, capsys, monkeypatch):
        from schist.__main__ import main

        monkeypatch.setattr("sys.argv", [
            "schist", "--vault", host.vault, "init", "--print-mcp-config",
            "--format", "cursor", "--identity", "laptop", "--agent-id", "claude-code",
            "--mcp-server-path", host.entry])
        with pytest.raises(SystemExit) as exit_info:
            main()
        assert exit_info.value.code == 0
        out = capsys.readouterr().out
        env = json.loads(out[out.index("{"):])["mcpServers"]["schist"]["env"]
        assert (env["SCHIST_AGENT_ID"], env["SCHIST_IDENTITY"]) == ("claude-code", "laptop")


class TestPrintMcpConfig:
    @pytest.fixture(autouse=True)
    def _no_host_paths(self, monkeypatch):
        # What is installed differs by machine; TestPrintMcpConfigPaths covers
        # how the paths are resolved.
        monkeypatch.setattr("schist.sync._node_path", lambda: "node")
        monkeypatch.setattr("schist.sync._client_env_paths", dict)

    def test_claude_emits_mcp_add_command(self, tmp_path, capsys):
        """`--format claude` prints a runnable `claude mcp add` command — Claude
        Code's user-scope config lives in ~/.claude.json, registered via the
        CLI rather than by hand-editing JSON.
        """
        from schist.sync import _dispatch_init

        fake_mcp = tmp_path / "fake-index.js"
        fake_mcp.write_text("// fake")
        _dispatch_init(_args(
            print_mcp_config=True,
            mcp_format="claude",
            vault=str(tmp_path),
            identity="test-agent",
            mcp_server_path=str(fake_mcp),
        ))
        out = capsys.readouterr().out
        assert "claude mcp add --scope user schist" in out
        assert "-e SCHIST_VAULT_PATH=" in out
        assert "-e SCHIST_AGENT_ID=test-agent" in out
        # Both identity vars are needed: SCHIST_AGENT_ID for MCP write
        # validation, SCHIST_IDENTITY for the auto-push to the hub.
        assert "-e SCHIST_IDENTITY=test-agent" in out
        assert f"node {fake_mcp}" in out
        # The runnable `claude mcp add` line must not be raw JSON (that was
        # the pre-#39 Claude Desktop format). The commented JSON fallback
        # added for #42 is fine; check `mcpServers` only appears in comment
        # lines, never as runnable output.
        for line in out.splitlines():
            if "mcpServers" in line:
                assert line.lstrip().startswith("#"), \
                    f"raw (uncommented) JSON leaked into output: {line!r}"

    def test_claude_emits_commented_json_fallback(self, tmp_path, capsys):
        """`--format claude` also prints a commented-out JSON snippet so users
        on older Claude Code CLIs (predating `mcp add` / `--scope`) can fall
        back to hand-editing ~/.claude.json. Surfaced by issue #42 — the move
        from raw JSON to `claude mcp add` in #39 left those users with no
        path forward when the runnable command errored.
        """
        import json as _json
        from schist.sync import _dispatch_init

        fake_mcp = tmp_path / "fake-index.js"
        fake_mcp.write_text("// fake")
        _dispatch_init(_args(
            print_mcp_config=True,
            mcp_format="claude",
            vault=str(tmp_path),
            identity="test-agent",
            mcp_server_path=str(fake_mcp),
        ))
        out = capsys.readouterr().out

        # Fallback header references ~/.claude.json (the actual user-scope
        # config file) and signals it's for older CLIs.
        assert "~/.claude.json" in out
        assert "Fallback" in out or "fallback" in out

        # Locate the JSON fallback block by its opening "# {" line, then
        # walk consecutive "# "-prefixed lines until the comment block ends.
        # Robust to json.dumps indent changes (was previously coupled to
        # indent=2 via prefix-string filters that silently dropped lines on
        # other indents).
        lines = out.splitlines()
        start = lines.index("# {")
        block = []
        for line in lines[start:]:
            if not line.startswith("# "):
                break
            block.append(line[2:])
        parsed = _json.loads("\n".join(block))
        assert parsed == {
            "mcpServers": {
                "schist": {
                    "command": "node",
                    "args": [str(fake_mcp)],
                    "env": {
                        "SCHIST_VAULT_PATH": str(tmp_path),
                        "SCHIST_AGENT_ID": "test-agent",
                        "SCHIST_IDENTITY": "test-agent",
                    },
                }
            }
        }

    def test_claude_without_identity_omits_agent_vars(self, tmp_path, capsys, monkeypatch):
        from schist.sync import _dispatch_init

        # _print_mcp_config falls back to SCHIST_IDENTITY in the env when
        # --identity isn't passed. Strip it so this test exercises the
        # genuinely-no-identity branch regardless of the dev's shell.
        monkeypatch.delenv("SCHIST_IDENTITY", raising=False)
        monkeypatch.delenv("SCHIST_AGENT_ID", raising=False)

        fake_mcp = tmp_path / "fake-index.js"
        fake_mcp.write_text("// fake")
        _dispatch_init(_args(
            print_mcp_config=True,
            mcp_format="claude",
            vault=str(tmp_path),
            identity=None,
            mcp_server_path=str(fake_mcp),
        ))
        out = capsys.readouterr().out
        assert "-e SCHIST_VAULT_PATH=" in out
        assert "SCHIST_AGENT_ID" not in out
        assert "SCHIST_IDENTITY" not in out

    def test_cursor_format(self, tmp_path, capsys):
        from schist.sync import _dispatch_init

        fake_mcp = tmp_path / "fake-index.js"
        fake_mcp.write_text("// fake")
        _dispatch_init(_args(
            print_mcp_config=True,
            mcp_format="cursor",
            vault=str(tmp_path),
            identity="mac",
            mcp_server_path=str(fake_mcp),
        ))
        captured = capsys.readouterr()
        assert ".cursor/mcp.json" in captured.out

    def test_opencode_emits_mcp_add_command(self, tmp_path, capsys):
        """`--format opencode` prints a runnable `opencode mcp add` command,
        writing the V2 `mcp.servers` shape — #853."""
        from schist.sync import _dispatch_init

        fake_mcp = tmp_path / "fake-index.js"
        fake_mcp.write_text("// fake")
        _dispatch_init(_args(
            print_mcp_config=True,
            mcp_format="opencode",
            vault=str(tmp_path),
            identity="test-agent",
            mcp_server_path=str(fake_mcp),
        ))
        out = capsys.readouterr().out
        assert "opencode mcp add schist --global" in out
        assert "--env SCHIST_VAULT_PATH=" in out
        assert "--env SCHIST_AGENT_ID=test-agent" in out
        assert "--env SCHIST_IDENTITY=test-agent" in out
        assert f"node {fake_mcp}" in out
        # The runnable command line must not be raw JSON; everything after
        # the fallback marker, to the end of the output, stays commented.
        lines = out.splitlines()
        marker = next(i for i, l in enumerate(lines) if l.startswith("# Fallback"))
        for line in lines[marker:]:
            assert not line.strip() or line.startswith("#"), \
                f"raw (uncommented) text leaked into the fallback: {line!r}"
        # The command parses as one shell line: the --env pairs and the
        # `--` argv survive tokenizing.
        cmd = next(l for l in lines if l.startswith("opencode mcp add"))
        tokens = shlex.split(cmd)
        assert tokens[:5] == ["opencode", "mcp", "add", "schist", "--global"]
        assert f"SCHIST_VAULT_PATH={tmp_path}" in tokens
        assert "SCHIST_AGENT_ID=test-agent" in tokens
        assert tokens[tokens.index("--") + 1:] == ["node", str(fake_mcp)]

    def test_opencode_emits_commented_json_fallback(self, tmp_path, capsys):
        """The fallback block is the V2 shape `opencode.json` expects:
        servers under `mcp.servers`, the whole argv in `command`,
        variables under `environment`."""
        import json as _json
        from schist.sync import _dispatch_init

        fake_mcp = tmp_path / "fake-index.js"
        fake_mcp.write_text("// fake")
        _dispatch_init(_args(
            print_mcp_config=True,
            mcp_format="opencode",
            vault=str(tmp_path),
            identity="test-agent",
            mcp_server_path=str(fake_mcp),
        ))
        out = capsys.readouterr().out
        assert "~/.config/opencode/opencode.json" in out

        lines = out.splitlines()
        start = lines.index("# {")
        block = []
        for line in lines[start:]:
            if not line.startswith("# "):
                break
            block.append(line[2:])
        parsed = _json.loads("\n".join(block))
        assert parsed == {
            "mcp": {
                "servers": {
                    "schist": {
                        "type": "local",
                        "command": ["node", str(fake_mcp)],
                        "environment": {
                            "SCHIST_VAULT_PATH": str(tmp_path),
                            "SCHIST_AGENT_ID": "test-agent",
                            "SCHIST_IDENTITY": "test-agent",
                        },
                    }
                }
            }
        }

    def test_opencode_quotes_paths_with_spaces(self, tmp_path, capsys):
        """Same shell-quoting rule as the claude format: the printed
        `opencode mcp add` line must paste-run for paths with spaces —
        each value is one single-quoted argument, so a space never splits
        it."""
        from schist.sync import _dispatch_init

        spaced_dir = tmp_path / "with space"
        spaced_dir.mkdir()
        fake_mcp = spaced_dir / "fake index.js"
        fake_mcp.write_text("// fake")
        _dispatch_init(_args(
            print_mcp_config=True,
            mcp_format="opencode",
            vault=str(spaced_dir),
            identity="test-agent",
            mcp_server_path=str(fake_mcp),
        ))
        out = capsys.readouterr().out
        assert f"'SCHIST_VAULT_PATH={spaced_dir}'" in out
        assert f"node '{fake_mcp}'" in out
        cmd = next(l for l in out.splitlines() if l.startswith("opencode mcp add"))
        tokens = shlex.split(cmd)
        assert f"SCHIST_VAULT_PATH={spaced_dir}" in tokens
        assert tokens[tokens.index("--") + 1:] == ["node", str(fake_mcp)]

    def test_unknown_format_errors(self, tmp_path, capsys):
        """Unknown --format value exits 1 with a stderr message — guards the
        dispatch's else branch against silent no-ops on typos."""
        from schist.sync import _dispatch_init

        fake_mcp = tmp_path / "fake-index.js"
        fake_mcp.write_text("// fake")
        with pytest.raises(SystemExit) as exc:
            _dispatch_init(_args(
                print_mcp_config=True,
                mcp_format="bogus",
                vault=str(tmp_path),
                identity="test-agent",
                mcp_server_path=str(fake_mcp),
            ))
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "unknown --format value" in err
        assert "bogus" in err

    def test_claude_quotes_paths_with_spaces(self, tmp_path, capsys):
        """Vault paths or mcp paths containing spaces must be shell-quoted so
        the printed `claude mcp add` line is safe to paste-run (real-world
        case: macOS '~/Library/Application Support/...')."""
        from schist.sync import _dispatch_init

        spaced_dir = tmp_path / "with space"
        spaced_dir.mkdir()
        fake_mcp = spaced_dir / "fake-index.js"
        fake_mcp.write_text("// fake")
        _dispatch_init(_args(
            print_mcp_config=True,
            mcp_format="claude",
            vault=str(spaced_dir),
            identity="alice",
            mcp_server_path=str(fake_mcp),
        ))
        out = capsys.readouterr().out
        # shlex.quote wraps space-containing values in single quotes.
        assert f"'SCHIST_VAULT_PATH={spaced_dir}'" in out
        assert f"node '{fake_mcp}'" in out

    def test_no_files_created(self, tmp_path, capsys):
        from schist.sync import _dispatch_init

        fake_mcp = tmp_path / "fake-index.js"
        fake_mcp.write_text("// fake")
        before = set(tmp_path.rglob("*"))
        _dispatch_init(_args(
            print_mcp_config=True,
            vault=str(tmp_path),
            identity="test",
            mcp_server_path=str(fake_mcp),
        ))
        after = set(tmp_path.rglob("*"))
        assert before == after

    def test_requires_vault(self, capsys):
        from schist.sync import _dispatch_init

        with pytest.raises(SystemExit):
            _dispatch_init(_args(print_mcp_config=True, vault=None))

    def test_explicit_mcp_path(self, tmp_path, capsys):
        from schist.sync import _dispatch_init

        fake_mcp = tmp_path / "fake-index.js"
        fake_mcp.write_text("// fake")
        _dispatch_init(_args(
            print_mcp_config=True,
            vault=str(tmp_path),
            identity="test",
            mcp_server_path=str(fake_mcp),
        ))
        captured = capsys.readouterr()
        assert str(fake_mcp) in captured.out
