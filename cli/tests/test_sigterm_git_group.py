# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""SIGTERM to the CLI must also end the git it started (#1011).

`git commit` and `git push` run in their own process group, so the signal the
MCP server sends the CLI's group on timeout does not reach them by itself.
These tests run the real CLI, stall it in a git hook, and terminate it the way
the MCP server does.
"""

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import schist.git_ops as git_ops
from schist.sync import SpokeConfig, save_spoke_config


def _git(cwd, *args) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout


def _spoke(tmp_path: Path) -> tuple[Path, Path]:
    hub, vault = tmp_path / "hub.git", tmp_path / "vault"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(hub))
    _git(tmp_path, "init", "-q", "-b", "main", str(vault))
    _git(vault, "config", "user.email", "t@example.com")
    _git(vault, "config", "user.name", "t")
    _git(vault, "remote", "add", "origin", str(hub))
    (vault / ".gitignore").write_text(".schist/\n")
    (vault / "research").mkdir()
    (vault / "research" / "seed.md").write_text("seed\n")
    _git(vault, "add", ".")
    _git(vault, "commit", "-qm", "seed")
    _git(vault, "push", "-q", "-u", "origin", "main")
    save_spoke_config(str(vault), SpokeConfig(hub=str(hub), identity="t", scope="research"))
    return vault, hub


def _stalling_hook(repo_git_dir: Path, name: str, marker: Path, first: str = "") -> None:
    hook = repo_git_dir / "hooks" / name
    hook.write_text(f"#!/bin/sh\n{first}\ntouch '{marker}'\nsleep 60\n")
    hook.chmod(0o755)


def _processes() -> dict[int, tuple[int, str]]:
    """{pid: (parent pid, state)}; `ps` works on Linux and macOS."""
    out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,stat="], check=True,
                         capture_output=True, text=True).stdout
    return {int(p): (int(pp), st) for p, pp, st in (line.split() for line in out.splitlines())}


def _descendants(root: int) -> set[int]:
    table, found = _processes(), {root}
    while True:
        more = {p for p, (pp, _) in table.items() if pp in found} - found
        if not more:
            return found - {root}
        found |= more


def _running(pids: set[int]) -> set[int]:
    table = _processes()
    return {p for p in pids if p in table and not table[p][1].startswith("Z")}


def _terminate_while_stalled(vault: Path, marker: Path, *sync_args: str) -> None:
    """Run `schist sync ...`, wait for the hook, then time it out as
    mcp-server's runCommand does: SIGTERM to the group, SIGKILL 500 ms later."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("SCHIST_")}
    cli = subprocess.Popen(
        [sys.executable, "-m", "schist", "--vault", str(vault), "sync", *sync_args],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    tree: set[int] = set()
    try:
        deadline = time.monotonic() + 30
        while not marker.exists():
            assert cli.poll() is None, "the CLI exited before reaching the hook"
            assert time.monotonic() < deadline, "the hook never started"
            time.sleep(0.02)
        tree = _descendants(cli.pid)
        assert tree
        os.killpg(cli.pid, signal.SIGTERM)
        time.sleep(0.5)
        try:
            os.killpg(cli.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        assert cli.wait(timeout=5) == -signal.SIGTERM
        deadline = time.monotonic() + 3
        while _running(tree) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _running(tree), "git processes outlived the terminated CLI"
    finally:
        for pid in _running(tree | ({cli.pid} if cli.poll() is None else set())):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        cli.wait(timeout=5)


def _locks(*repos: Path) -> list[str]:
    return [str(p) for repo in repos for p in repo.rglob("*.lock")
            if ".schist" not in p.parts]


@pytest.mark.parametrize("first", ["", "trap '' TERM"], ids=["hook-exits", "hook-ignores-term"])
def test_terminated_push_leaves_no_git_running(tmp_path, first) -> None:
    vault, hub = _spoke(tmp_path)
    (vault / "research" / "a.md").write_text("a\n")
    _git(vault, "add", ".")
    _git(vault, "commit", "-qm", "a")
    _stalling_hook(hub, "pre-receive", tmp_path / "in-hook", first)

    _terminate_while_stalled(vault, tmp_path / "in-hook", "push", "--no-commit")

    assert _git(hub, "rev-parse", "main") != _git(vault, "rev-parse", "main")
    assert _locks(vault, hub) == []


@pytest.mark.parametrize("first", ["", "trap '' TERM"], ids=["hook-exits", "hook-ignores-term"])
def test_terminated_commit_leaves_no_git_or_lock(tmp_path, first) -> None:
    vault, _ = _spoke(tmp_path)
    (vault / "research" / "a.md").write_text("a\n")
    head = _git(vault, "rev-parse", "HEAD")
    _stalling_hook(vault / ".git", "pre-commit", tmp_path / "in-hook", first)

    _terminate_while_stalled(vault, tmp_path / "in-hook", "push")

    assert _git(vault, "rev-parse", "HEAD") == head
    assert _locks(vault) == []


def test_terminated_commit_holding_ref_locks_leaves_none(tmp_path) -> None:
    """git removes the ref locks it holds on SIGTERM; after SIGKILL they stay."""
    vault, _ = _spoke(tmp_path)
    (vault / "research" / "a.md").write_text("a\n")
    _stalling_hook(vault / ".git", "reference-transaction", tmp_path / "in-hook",
                   '[ "$1" = prepared ] || exit 0')

    _terminate_while_stalled(vault, tmp_path / "in-hook", "push")

    assert _locks(vault) == []


def test_terminated_after_commit_landed_keeps_the_commit(tmp_path) -> None:
    vault, _ = _spoke(tmp_path)
    (vault / "research" / "a.md").write_text("a\n")
    head = _git(vault, "rev-parse", "HEAD")
    _stalling_hook(vault / ".git", "post-commit", tmp_path / "in-hook")

    _terminate_while_stalled(vault, tmp_path / "in-hook", "push")

    assert _git(vault, "rev-parse", "HEAD") != head
    assert _git(vault, "status", "--porcelain") == ""
    assert _locks(vault) == []


def test_terminated_pull_leaves_no_git_running(tmp_path) -> None:
    """Pull runs git in the CLI's own group, so the group signal reaches it."""
    vault, hub = _spoke(tmp_path)
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(hub), str(other))
    _git(other, "-c", "user.name=o", "-c", "user.email=o@example.com",
         "commit", "-q", "--allow-empty", "-m", "from another spoke")
    _git(other, "push", "-q", "origin", "main")
    _stalling_hook(vault / ".git", "post-checkout", tmp_path / "in-hook")

    _terminate_while_stalled(vault, tmp_path / "in-hook", "pull")


@pytest.mark.parametrize("handler", [signal.SIG_DFL, signal.SIG_IGN], ids=["default", "claimed"])
def test_run_group_killable_leaves_sigterm_as_it_found_it(tmp_path, handler) -> None:
    previous = signal.signal(signal.SIGTERM, handler)
    try:
        git_ops.run_group_killable(["git", "--version"], cwd=tmp_path, timeout=30)
        assert signal.getsignal(signal.SIGTERM) == handler
    finally:
        signal.signal(signal.SIGTERM, previous)


def test_run_group_killable_works_outside_the_main_thread(tmp_path) -> None:
    results = []
    thread = threading.Thread(target=lambda: results.append(
        git_ops.run_group_killable(["git", "--version"], cwd=tmp_path, timeout=30)))
    thread.start()
    thread.join()
    assert results[0].returncode == 0
