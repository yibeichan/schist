# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""`schist add` and `schist link` refuse an agent-instruction file the hub
would refuse from this spoke, before anything is written (#1025, #1027)."""

import os
import subprocess
import sys

import pytest

REFUSAL = "coding agents load"


def _git(vault, *args):
    return subprocess.run(["git", *args], cwd=vault, check=True,
                          capture_output=True, text=True).stdout


def _vault(tmp_path, *, spoke=True, write="[research, notes, shared/skills]"):
    vault = tmp_path / "vault"
    for directory in ("research", "notes", "shared/skills/x", ".claude"):
        (vault / directory).mkdir(parents=True)
    for note in ("research/CLAUDE.md", "research/plain.md",
                 "shared/skills/x/CLAUDE.md", ".claude/rules.md"):
        (vault / note).write_text("---\ntitle: T\n---\n\nbody\n", encoding="utf-8")
    (vault / "vault.yaml").write_text(
        "name: t\nvault_version: 1\nscope_convention: subdirectory\n"
        "participants: [{name: alpha, type: spoke}]\n"
        f"access: {{alpha: {{read: ['*'], write: {write}}}}}\n", encoding="utf-8")
    _git(vault, "init", "-q")
    _git(vault, "config", "user.email", "t@example.invalid")
    _git(vault, "config", "user.name", "t")
    _git(vault, "add", "-A")
    _git(vault, "commit", "-qm", "init")
    if spoke:
        (vault / ".schist").mkdir()
        (vault / ".schist" / "spoke.yaml").write_text(
            "hub: h\nidentity: alpha\nscope: research\n", encoding="utf-8")
    return vault


def _schist(vault, *args):
    return subprocess.run(
        [sys.executable, "-m", "schist", "--vault", str(vault), *args],
        capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)


def _state(vault):
    """HEAD plus every path and its bytes, directories included."""
    tree = {}
    for root, dirs, files in os.walk(vault):
        dirs[:] = [d for d in dirs if d not in (".git", ".schist")]
        for name in dirs:
            tree[os.path.relpath(os.path.join(root, name), vault)] = None
        for name in files:
            path = os.path.join(root, name)
            with open(path, "rb") as f:
                tree[os.path.relpath(path, vault)] = f.read()
    return _git(vault, "rev-parse", "HEAD"), tree


def _add(vault, directory, title="My note"):
    return _schist(vault, "add", "--title", title, f"--dir={directory}", "--body", "b")


def _link(vault, source):
    return _schist(vault, "link", "--source", source, "--target", "research/plain.md",
                   "--type", "extends")


@pytest.mark.parametrize("directory", [
    ".claude", "./.claude", ".claude/", "notes/.claude", "notes/.CURSOR/deep",
    "research//.codex/.", "alias", "alias/new",
])
def test_add_refuses_an_agent_directory(tmp_path, directory):
    vault = _vault(tmp_path)
    (vault / "alias").symlink_to(".claude")
    before = _state(vault)
    result = _add(vault, directory)
    assert result.returncode == 1, result.stdout + result.stderr
    assert REFUSAL in result.stderr and "--dir" in result.stderr
    assert _state(vault) == before


@pytest.mark.parametrize("source", [
    "research/CLAUDE.md", "./research/CLAUDE.md", "research//CLAUDE.md",
    ".claude/rules.md", "alias/rules.md",
])
def test_link_refuses_an_agent_file(tmp_path, source):
    vault = _vault(tmp_path)
    (vault / "alias").symlink_to(".claude")
    before = _state(vault)
    result = _link(vault, source)
    assert result.returncode == 1, result.stdout + result.stderr
    assert REFUSAL in result.stderr
    assert _state(vault) == before


@pytest.mark.parametrize("options", [
    {"spoke": False}, {"write": "['*']"},
], ids=["standalone", "wildcard"])
def test_unrestricted_writers_keep_agent_files(tmp_path, options):
    vault = _vault(tmp_path, **options)
    added = _add(vault, ".claude")
    assert added.returncode == 0, added.stderr
    linked = _link(vault, "research/CLAUDE.md")
    assert linked.returncode == 0, linked.stderr
    assert _git(vault, "status", "--porcelain", "--", "research", ".claude") == ""


def test_limited_spoke_keeps_ordinary_notes_and_shared_skills(tmp_path):
    vault = _vault(tmp_path)
    for directory in ("notes", "shared/skills/.claude", "./shared/skills/x/"):
        added = _add(vault, directory, title=f"Claude {directory}")
        assert added.returncode == 0, added.stderr
    for source in ("research/plain.md", "shared/skills/x/CLAUDE.md"):
        linked = _link(vault, source)
        assert linked.returncode == 0, linked.stderr
    assert _git(vault, "status", "--porcelain", "--", "notes", "research", "shared") == ""
