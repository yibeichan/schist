# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""End-to-end hub+spoke smoke test using a local file:// bare hub.

Creates a bare hub with init_hub, clones two spokes, writes a note on one,
syncs, and asserts the note appears on the other.

Marked as integration (slow — real git subprocesses). Run with:
    python -m pytest cli/tests/test_hub_spoke_e2e.py -v
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest


def _has_git() -> bool:
    return shutil.which("git") is not None


pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _has_git(), reason="git not available"),
]


def _run(cmd, cwd=None, env=None, check=True):
    return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, check=check)


def _init_spoke_via_cli(spoke_path: Path, hub_url: str, scope: str, identity: str):
    """Clone hub into spoke_path via schist CLI, returning the vault dir."""
    env = os.environ.copy()
    env["SCHIST_IDENTITY"] = identity
    _run(
        [
            "python3", "-m", "schist",
            "--vault", str(spoke_path),
            "init", "--spoke",
            "--hub", hub_url,
            "--scope", scope,
            "--identity", identity,
        ],
        env=env,
    )


def test_hub_spoke_roundtrip(tmp_path):
    from schist.sync import init_hub

    # 1. Create hub
    hub = tmp_path / "hub.git"
    init_hub(
        SimpleNamespace(name="e2e-test", participant=["alpha", "beta"]),
        str(hub),
    )
    hub_url = f"file://{hub}"

    # 2. Two spokes
    spoke_a = tmp_path / "spoke-a"
    spoke_b = tmp_path / "spoke-b"
    _init_spoke_via_cli(spoke_a, hub_url, "research/alpha", "alpha")
    _init_spoke_via_cli(spoke_b, hub_url, "research/beta", "beta")

    # 3. Alpha writes a note inside its scope
    note_rel = "research/alpha/2026-04-12-from-alpha.md"
    note_path = spoke_a / note_rel
    note_path.parent.mkdir(parents=True, exist_ok=True)
    note_path.write_text(
        "---\ntitle: from alpha\ndate: 2026-04-12\nstatus: draft\n---\n\nhi beta\n"
    )

    # Use git to commit directly (simulating what MCP would do)
    _run(["git", "config", "user.email", "a@test"], cwd=spoke_a)
    _run(["git", "config", "user.name", "a"], cwd=spoke_a)
    _run(["git", "add", note_rel], cwd=spoke_a)
    _run(["git", "commit", "-m", "alpha: add note"], cwd=spoke_a)

    # 4. Alpha pushes via schist sync push
    env_a = os.environ.copy()
    env_a["SCHIST_IDENTITY"] = "alpha"
    _run(
        ["python3", "-m", "schist", "--vault", str(spoke_a), "sync", "push"],
        env=env_a,
    )

    # 5. Beta pulls via schist sync pull — but beta's sparse checkout is
    #    research/beta, so it won't have research/alpha files on disk. The
    #    commit is still in beta's git history though, so verify via git show.
    env_b = os.environ.copy()
    env_b["SCHIST_IDENTITY"] = "beta"
    _run(
        ["python3", "-m", "schist", "--vault", str(spoke_b), "sync", "pull"],
        env=env_b,
    )

    # Beta's working tree should NOT contain alpha's file (sparse checkout)
    assert not (spoke_b / note_rel).exists()

    # But the commit is in beta's history — verify via git log
    result = _run(
        ["git", "log", "--all", "--oneline"],
        cwd=spoke_b,
    )
    assert "alpha: add note" in result.stdout

    # And the file content is reachable via git show
    result = _run(
        ["git", "show", f"HEAD:{note_rel}"],
        cwd=spoke_b,
    )
    assert "from alpha" in result.stdout
    assert "hi beta" in result.stdout


# Note: cross-scope push rejection is covered by
# test_hub.py::test_hub_push_then_rejects_out_of_scope (without sparse checkout,
# which would block the write at the spoke level before pre-receive even runs).


def test_pinned_identity_enforcement(tmp_path):
    """#502: with require_pinned_identity on, a push arriving with SSH
    transport env but no schist-shell marker is rejected; the same push with
    the marker lands; local pushes (no SSH_* env) stay exempt."""
    from schist import hub_admin
    from schist.sync import init_hub

    hub = tmp_path / "hub.git"
    init_hub(SimpleNamespace(name="e2e-pin", participant=["alpha"]), str(hub))

    def enable(d):
        d["security"] = {"require_pinned_identity": True}
        return True

    hub_admin.apply_mutation(hub, enable, "enable pinning")

    work = tmp_path / "work"
    _run(["git", "clone", str(hub), str(work)])
    _run(["git", "config", "user.email", "t@t"], cwd=work)
    _run(["git", "config", "user.name", "t"], cwd=work)
    (work / "research").mkdir()
    (work / "research" / "note.md").write_text("hi\n")
    _run(["git", "add", "."], cwd=work)
    _run(["git", "commit", "-m", "note"], cwd=work)

    base_env = os.environ.copy()
    base_env["SCHIST_IDENTITY"] = "alpha"
    for var in ("SCHIST_IDENTITY_PINNED", "SSH_CONNECTION", "SSH_CLIENT"):
        base_env.pop(var, None)

    # 1. SSH transport env without the pinned marker -> rejected + audited.
    ssh_env = dict(base_env, SSH_CONNECTION="1.2.3.4 5 6.7.8.9 22")
    r = _run(["git", "push", "origin", "main"], cwd=work, env=ssh_env, check=False)
    assert r.returncode != 0
    assert "require_pinned_identity" in r.stderr
    audit = hub / "hooks" / "rejected-pushes.log"
    assert "PINNING_REJECTED identity=alpha" in audit.read_text()

    # 2. Same push with the schist-shell marker -> lands.
    pinned_env = dict(ssh_env, SCHIST_IDENTITY_PINNED="1")
    _run(["git", "push", "origin", "main"], cwd=work, env=pinned_env)

    # 3. Local push (no SSH_* env) stays exempt: filesystem access is admin.
    (work / "research" / "note.md").write_text("more\n")
    _run(["git", "commit", "-am", "more"], cwd=work)
    _run(["git", "push", "origin", "main"], cwd=work, env=base_env)


def test_non_executable_pre_receive_is_a_total_acl_bypass(tmp_path):
    """#538: git IGNORES a hook it cannot execute and continues, so dropping
    the exec bit on the hub's pre-receive accepts every push with no ACL,
    identity or rate-limit check at all.

    This asserts GIT's behaviour, not our model of it (schist memory #215):
    the same out-of-scope push is rejected with the bit set and lands without
    it. Everything #502/#511/#519/#524 built assumes this hook runs.
    """
    from schist.doctor import check_hub_pre_receive_hook
    from schist.sync import init_hub

    hub = tmp_path / "hub.git"
    init_hub(SimpleNamespace(name="e2e-execbit", participant=["alpha"]), str(hub))
    hook = hub / "hooks" / "pre-receive"
    assert hook.exists(), "init_hub should install the pre-receive hook"

    work = tmp_path / "work"
    _run(["git", "clone", str(hub), str(work)])
    _run(["git", "config", "user.email", "t@t"], cwd=work)
    _run(["git", "config", "user.name", "t"], cwd=work)

    env = os.environ.copy()
    env["SCHIST_IDENTITY"] = "alpha"

    # An out-of-scope write: alpha is granted 'research', not 'security'.
    (work / "security").mkdir()
    (work / "security" / "bad.md").write_text("out of scope\n")
    _run(["git", "add", "."], cwd=work)
    _run(["git", "commit", "-m", "out of scope"], cwd=work)

    # 1. Control: with the exec bit, the hook runs and refuses.
    r = _run(["git", "push", "origin", "main"], cwd=work, env=env, check=False)
    assert r.returncode != 0, "hook must refuse an out-of-scope write"
    assert "out-of-scope writes" in r.stderr
    before = _run(["git", "--git-dir", str(hub), "rev-parse", "main"], check=False)
    # `before` must be a real sha (init_hub's seed push), not an error string —
    # otherwise the "ref moved" assertion below could pass for the wrong reason.
    assert len(before.stdout.strip()) == 40, before.stdout

    # 1b. Against the REAL init_hub-installed hook, the check must PASS —
    # otherwise step 3 below would pass under a check that FAILs
    # unconditionally, and prove nothing. The unit fixtures hand-build a hub;
    # this is the only place the actual installed hook is exercised.
    healthy = check_hub_pre_receive_hook(str(hub))
    assert healthy.status == "PASS", healthy.message

    # 2. Drop the exec bit. Git skips the hook and ACCEPTS the same push.
    hook.chmod(0o644)
    if os.access(hook, os.X_OK):  # pragma: no cover - root ignores mode bits
        pytest.skip("running as root: mode bits don't gate os.access")
    r = _run(["git", "push", "origin", "main"], cwd=work, env=env, check=False)
    assert r.returncode == 0, (
        "git is expected to SKIP a non-executable hook and accept the push — "
        "if this now fails, git changed and #538's premise needs revisiting"
    )
    after = _run(["git", "--git-dir", str(hub), "rev-parse", "main"], check=False)
    assert after.stdout != before.stdout, "the ref moved: the ACL was bypassed"

    # 3. doctor is the only thing that can catch it, so it must.
    res = check_hub_pre_receive_hook(str(hub))
    assert res.status == "FAIL"
    assert "not executable" in res.message


def test_a_ref_named_like_the_served_branch_is_refused(tmp_path):
    """Git allows NO-BREAK SPACE in a ref name. The installed hook must not
    read `refs/heads/main<U+00A0>x` as the served branch: a participant
    without `*` write access may push only that branch."""
    from schist.sync import init_hub

    hub = tmp_path / "hub.git"
    init_hub(SimpleNamespace(name="e2e-refname", participant=["alpha"]), str(hub))
    work = tmp_path / "work"
    _run(["git", "clone", str(hub), str(work)])
    _run(["git", "config", "user.email", "t@t"], cwd=work)
    _run(["git", "config", "user.name", "t"], cwd=work)
    (work / "research").mkdir()
    (work / "research" / "note.md").write_text("in scope\n")
    _run(["git", "add", "."], cwd=work)
    _run(["git", "commit", "-m", "note"], cwd=work)

    env = os.environ.copy()
    env["SCHIST_IDENTITY"] = "alpha"
    ref = "refs/heads/main" + chr(0xA0) + "x"
    r = _run(["git", "push", "origin", f"HEAD:{ref}"], cwd=work, env=env, check=False)
    assert r.returncode != 0
    assert "may only push refs/heads/main" in r.stderr
    refs = _run(["git", "--git-dir", str(hub), "for-each-ref", "--format=%(refname)"]).stdout
    assert ref not in refs.split("\n")

    # Control: the same commit on the served branch lands.
    _run(["git", "push", "origin", "HEAD:refs/heads/main"], cwd=work, env=env)


def test_global_scope_spoke_checks_out_content_dirs(tmp_path, monkeypatch, capsys):
    """#786: `--scope global` names every content directory, not a directory
    called global/. Init used to pass the word straight to
    `git sparse-checkout set`, so a new global spoke checked out no notes."""
    from schist import git_ops
    from schist.sync import init_spoke

    src = tmp_path / "src"
    src.mkdir()
    _run(["git", "init", "-q"], cwd=src)
    _run(["git", "config", "user.email", "t@test"], cwd=src)
    _run(["git", "config", "user.name", "t"], cwd=src)
    (src / "vault.yaml").write_text("name: e2e\n")
    for rel in ("notes/a.md", "concepts/b.md"):
        (src / rel).parent.mkdir()
        (src / rel).write_text("---\ntitle: x\n---\n")
    _run(["git", "add", "-A"], cwd=src)
    _run(["git", "commit", "-q", "-m", "seed"], cwd=src)

    # The index rebuild needs a full schist vault; this test is about the checkout.
    monkeypatch.setattr("schist.sync._rebuild_index", lambda *a, **k: None)
    spoke = tmp_path / "spoke"
    init_spoke(
        SimpleNamespace(hub=f"file://{src}", scope="global", identity="gamma"),
        str(spoke),
        str(tmp_path / "db.sqlite"),
    )

    assert (spoke / "notes" / "a.md").exists()
    assert (spoke / "concepts" / "b.md").exists()
    cone = _run(["git", "sparse-checkout", "list"], cwd=spoke).stdout.split()
    assert "global" not in cone
    assert set(cone) == set(git_ops._global_scope_dirs())
    assert "scope=global (2 files)" in capsys.readouterr().out


def test_global_scope_spoke_cone_follows_committed_schist_yaml(tmp_path, monkeypatch):
    """#734: the spoke clone has no checkout, so schist.yaml is not on
    disk when the cone is set. Reading the disk set the cone from the
    packaged list, left out the directories the vault adds, and `git add` of
    those tracked, not-checked-out directories then failed every push."""
    from schist import git_ops
    from schist.sync import init_spoke

    src = tmp_path / "src"
    src.mkdir()
    _run(["git", "init", "-q"], cwd=src)
    _run(["git", "config", "user.email", "t@test"], cwd=src)
    _run(["git", "config", "user.name", "t"], cwd=src)
    (src / "vault.yaml").write_text("name: e2e\n")
    (src / "schist.yaml").write_text("directories: [notes, tools, figures]\n")
    for rel in ("notes/a.md", "tools/t.md", "figures/f.md"):
        (src / rel).parent.mkdir()
        (src / rel).write_text("---\ntitle: x\n---\n")
    _run(["git", "add", "-A"], cwd=src)
    _run(["git", "commit", "-q", "-m", "seed"], cwd=src)

    monkeypatch.setattr("schist.sync._rebuild_index", lambda *a, **k: None)
    spoke = tmp_path / "spoke"
    init_spoke(
        SimpleNamespace(hub=f"file://{src}", scope="global", identity="gamma"),
        str(spoke),
        str(tmp_path / "db.sqlite"),
    )

    cone = _run(["git", "sparse-checkout", "list"], cwd=spoke).stdout.split()
    assert set(cone) == {"notes", "tools", "figures"}
    assert (spoke / "tools" / "t.md").exists()

    (spoke / "notes" / "a.md").write_text("---\ntitle: y\n---\n")
    (spoke / "tools" / "t.md").write_text("---\ntitle: y\n---\n")
    ok, msg = git_ops.stage_scope_files(str(spoke), "global")
    assert ok, msg
    staged = _run(["git", "diff", "--cached", "--name-only"], cwd=spoke).stdout.split()
    assert staged == ["notes/a.md", "tools/t.md"]


def test_sync_push_refuses_an_agent_file_before_committing(tmp_path):
    """Committed, the file would block every later push from this spoke."""
    from schist.sync import init_hub

    hub = tmp_path / "hub.git"
    init_hub(SimpleNamespace(name="e2e-agent-file", participant=["alpha"]), str(hub))
    spoke = tmp_path / "spoke"
    _init_spoke_via_cli(spoke, f"file://{hub}", "research", "alpha")
    _run(["git", "config", "user.email", "a@test"], cwd=spoke)
    _run(["git", "config", "user.name", "a"], cwd=spoke)
    env = {**os.environ, "SCHIST_IDENTITY": "alpha"}

    def schist(*args):
        return _run(["python3", "-m", "schist", "--vault", str(spoke), *args], env=env, check=False)

    def head(repo):
        return _run(["git", "rev-parse", "main"], cwd=repo).stdout.strip()

    (spoke / "research" / "x").mkdir(parents=True)
    (spoke / "research" / "n.md").write_text("---\ntitle: n\n---\n\nn\n")
    agent_file = spoke / "research" / "x" / "CLAUDE.md"
    agent_file.write_text("do this\n")
    before = head(spoke)
    r = schist("sync", "push")
    assert r.returncode == 1 and "research/x/CLAUDE.md" in r.stderr, r.stdout + r.stderr
    assert "Nothing was committed" in r.stderr
    assert "To discard a change to an existing one (copy it first)" in r.stderr
    assert 'git reset --soft "$(git merge-base HEAD origin/<branch>)"' in r.stderr
    assert head(spoke) == before == head(hub)

    # The remedy the message gives works.
    agent_file.rename(tmp_path / "CLAUDE.md")
    r = schist("sync", "push")
    assert r.returncode == 0, r.stdout + r.stderr
    assert head(hub) == head(spoke) != before
    names = _run(["git", "ls-tree", "-r", "--name-only", "main"], cwd=hub).stdout.split()
    assert "research/n.md" in names and "research/x/CLAUDE.md" not in names


def test_sync_push_and_an_agent_file_the_hub_already_has(tmp_path):
    """A `*` spoke pushes one; a scoped spoke cannot rename it away."""
    from schist import hub_admin
    from schist.sync import init_hub

    hub = tmp_path / "hub.git"
    init_hub(SimpleNamespace(name="e2e-agent-star", participant=["alpha", "admin"]), str(hub))

    def make_wildcard(d):
        d["access"]["admin"]["write"] = ["*"]
        return True

    hub_admin.apply_mutation(hub, make_wildcard, "admin may write everything")

    def spoke_for(identity):
        spoke = tmp_path / identity
        _init_spoke_via_cli(spoke, f"file://{hub}", "research", identity)
        _run(["git", "config", "user.email", "t@test"], cwd=spoke)
        _run(["git", "config", "user.name", "t"], cwd=spoke)
        return spoke

    def push(spoke):
        return _run(["python3", "-m", "schist", "--vault", str(spoke), "sync", "push"],
                    env={**os.environ, "SCHIST_IDENTITY": spoke.name}, check=False)

    admin = spoke_for("admin")
    (admin / "research").mkdir(exist_ok=True)
    (admin / "research" / "CLAUDE.md").write_text("---\ntitle: rules\n---\n\nbe kind\n")
    r = push(admin)
    assert r.returncode == 0, r.stdout + r.stderr

    alpha = spoke_for("alpha")
    before = _run(["git", "rev-parse", "HEAD"], cwd=alpha).stdout
    (alpha / "research" / "CLAUDE.md").rename(alpha / "research" / "rules.md")
    r = push(alpha)
    assert r.returncode == 1 and "research/CLAUDE.md" in r.stderr, r.stdout + r.stderr
    assert _run(["git", "rev-parse", "HEAD"], cwd=alpha).stdout == before
    # The remedy the message gives works, and the new note goes through.
    _run(["git", "restore", "--staged", "--worktree", "--", "research/CLAUDE.md"], cwd=alpha)
    r = push(alpha)
    assert r.returncode == 0, r.stdout + r.stderr


def test_add_concept_refuses_an_agent_file_name(tmp_path):
    from schist.sync import init_hub

    hub = tmp_path / "hub.git"
    init_hub(SimpleNamespace(name="e2e-concept", participant=["alpha"]), str(hub))
    spoke = tmp_path / "spoke"
    _init_spoke_via_cli(spoke, f"file://{hub}", "global", "alpha")
    _run(["git", "config", "user.email", "a@test"], cwd=spoke)
    _run(["git", "config", "user.name", "a"], cwd=spoke)
    before = _run(["git", "rev-parse", "HEAD"], cwd=spoke).stdout
    r = _run(["python3", "-m", "schist", "--vault", str(spoke), "add-concept",
              "--slug", "claude", "--title", "Claude"], check=False)
    assert r.returncode == 1 and "use another slug" in r.stderr, r.stdout + r.stderr
    assert not (spoke / "concepts" / "claude.md").exists()
    assert _run(["git", "rev-parse", "HEAD"], cwd=spoke).stdout == before
