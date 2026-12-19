# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""Spoke sync operations: init, pull, push. Also hub init."""

from __future__ import annotations

import contextlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

from . import git_ops
from .acl import ACLError, NAME_RE, parse_vault_data
from .spoke_config import (
    SpokeConfig, SpokeConfigError, is_spoke, load_spoke_config, save_spoke_config,
)

# Historical default for the now-deprecated --scope-prefix flag. Retained
# only so init_hub can detect a user-supplied custom value and warn. Keep
# in sync with the argparse default in __main__.py (which imports it).
_SCOPE_PREFIX_LEGACY_DEFAULT = "research"

# The init-path seed `git push` executes the just-installed pre-receive hook
# (cold python3 + `import schist` + ACL machinery) — the same legitimately-
# slow workload that gives git_ops.commit()'s hook-running tier
# COMMIT_TIMEOUT=120 instead of the 30-60s lock-shaped tier. Module-level so
# tests can shrink it instead of stalling a real hook for two minutes.
SEED_PUSH_TIMEOUT = 120


class _InitError(Exception):
    """Raised by init_* build steps so the outer function can clean up staging."""


PRE_RECEIVE_HOOK = """\
#!/usr/bin/env python3
\"\"\"Git pre-receive hook — enforces vault.yaml ACL on pushes.

Installed by `schist init --hub`. Requires the schist package to be
importable by `python3` on this host
(pip install -e <schist>/cli, or uv pip install --system -e <schist>/cli).
\"\"\"

import sys

from schist.pre_receive import main

sys.exit(main())
"""


POST_COMMIT_HOOK = r"""#!/bin/sh
# schist post-commit hook — re-ingest vault into SQLite after every commit
# schist-hook-version: 7

VAULT_ROOT=$(git rev-parse --show-toplevel)
DB_PATH="$VAULT_ROOT/.schist/schist.db"
mkdir -p "$VAULT_ROOT/.schist"

# Find ingest.py: env var, then common locations
if [ -n "$SCHIST_INGEST_SCRIPT" ] && [ -f "$SCHIST_INGEST_SCRIPT" ]; then
    INGEST="$SCHIST_INGEST_SCRIPT"
elif [ -f "$VAULT_ROOT/.schist/ingest.py" ]; then
    INGEST="$VAULT_ROOT/.schist/ingest.py"
elif command -v schist-ingest >/dev/null 2>&1; then
    schist-ingest --vault "$VAULT_ROOT" --db "$DB_PATH"
    exit $?
else
    echo "schist: ingest.py not found. Set SCHIST_INGEST_SCRIPT or install schist."
    exit 0
fi

python3 "$INGEST" --vault "$VAULT_ROOT" --db "$DB_PATH"
"""


# Bump HOOK_VERSION when you change PRE_COMMIT_HOOK or POST_COMMIT_HOOK so that
# `schist doctor` can detect spokes running stale hook templates. The matching
# `# schist-hook-version: N` line lives inside each hook script body. A user
# who has intentionally customized their hook can replace the version line
# with `# schist-hook-version: pinned` to silence the staleness warning.
HOOK_VERSION = 7

PRE_COMMIT_HOOK = r"""#!/bin/sh
# schist pre-commit hook — reject staged files containing secrets
# schist-hook-version: 7

# Patterns intentionally require a left boundary on token prefixes so substrings
# like "task-..." inside a filename don't trigger on "sk-...", and require a
# quoted value for password/api_key so docs prose ("set `password = <value>`")
# doesn't trip the guard. See issue #103 for the false-positive cases.
PATTERNS="(^|[^A-Za-z0-9])sk-[A-Za-z0-9_-]{20,}|(^|[^A-Za-z0-9])ghp_[A-Za-z0-9]{20,}|(^|[^A-Za-z0-9])ghs_[A-Za-z0-9]{20,}|(^|[^A-Za-z0-9])AKIA[A-Z0-9]{16}|-----BEGIN [A-Z ]+PRIVATE KEY-----|password\s*=\s*[\"'][^\"' ]+[\"']|api_key\s*=\s*[\"'][^\"' ]+[\"']"

# Sandboxed hosts can inherit a per-process TMPDIR whose parent has already
# been removed. Fall back to the system temp directory rather than making a
# valid commit depend on stale ambient process state. Do not mkdir an
# untrusted TMPDIR: it may point outside the paths this hook should mutate.
TMP_BASE=${TMPDIR:-/tmp}
if [ ! -d "$TMP_BASE" ] || [ ! -w "$TMP_BASE" ] || [ ! -x "$TMP_BASE" ]; then
    TMP_BASE=/tmp
fi
STAGED_FILES=$(mktemp "$TMP_BASE/schist-pre-commit.XXXXXX") || exit 1
trap 'rm -f "$STAGED_FILES"' EXIT HUP INT TERM

if ! git diff --cached --name-only -z --diff-filter=ACMR > "$STAGED_FILES"; then
    echo "ERROR: could not enumerate staged files — aborting commit rather than skipping the guard."
    echo "If this is intentional, use git commit --no-verify"
    exit 1
fi
if [ ! -s "$STAGED_FILES" ]; then
    exit 0
fi

# Filenames reach the scanner only as positional argv slots — never spliced
# into script text — so no filename byte can break out of its argument. No -I
# also matters: BSD xargs' -I replacement buffer is 255 bytes, so a longer
# staged path aborted the whole scan and the secret guard was silently
# skipped (#279). The scan now fails closed if xargs/sh themselves error.
# The explicit-stage ":0:$f" form is required: a bare ":$f" on a file named
# "0:evil.md" parses as "stage 0 of evil.md", silently scanning the wrong
# blob (or none); after the second colon the path is taken literally.
if ! MATCH=$(xargs -0 sh -c 'pat="$1"; shift
for f in "$@"; do
    git show ":0:$f" 2>/dev/null | grep -qE "$pat" && printf "%s\n" "$f"
done
exit 0' sh "$PATTERNS" < "$STAGED_FILES"); then
    echo "ERROR: secret scan could not run — aborting commit rather than skipping the guard."
    echo "If this is intentional, use git commit --no-verify"
    exit 1
fi
if [ -n "$MATCH" ]; then
    echo "ERROR: Potential secret detected in staged files:"
    echo "$MATCH" | sed 's/^/  /'
    echo ""
    echo "If this is intentional, use git commit --no-verify"
    exit 1
fi

exit 0
"""


def _atomic_write_hook(hook_path: Path, body: str) -> None:
    """Write `body` to `hook_path` atomically + executable.

    A naive `write_text` then `chmod` leaves a window where a concurrent git
    invocation could `exec` a half-written shell script. We write to a sibling
    `.tmp` file (same directory ⇒ same filesystem ⇒ rename is atomic on POSIX)
    and `os.replace` over the target.
    """
    fd, tmp_str = tempfile.mkstemp(
        prefix=f".{hook_path.name}.", suffix=".tmp", dir=hook_path.parent,
    )
    tmp = Path(tmp_str)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
        tmp.chmod(0o755)
        os.replace(tmp, hook_path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _install_local_hooks(vault_path) -> None:
    """Install both hooks in the vault's own Git directory during init."""
    hooks_dir = Path(vault_path) / ".git" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write_hook(hooks_dir / "post-commit", POST_COMMIT_HOOK)
    _atomic_write_hook(hooks_dir / "pre-commit", PRE_COMMIT_HOOK)



def _inactive_hooks_warning(vault_path: Path) -> str | None:
    """Check the installed location so conditional Git configuration applies."""
    hooks_dir = Path(vault_path) / ".git" / "hooks"
    from .doctor import _configured_hooks_path, _effective_hooks_dir

    configured = _configured_hooks_path(["-C", str(vault_path)])
    if configured is None:
        return None
    effective, _, error = _effective_hooks_dir(str(vault_path))
    if effective is not None and not error:
        try:
            if effective.resolve() == hooks_dir.resolve():
                return None
        except OSError:
            pass
    if configured == "":
        where = "core.hooksPath is set to an empty value, so Git runs no hooks"
    elif os.path.isabs(configured):
        where = f"core.hooksPath is set to '{configured}', so Git runs hooks from there"
    else:
        where = (
            f"core.hooksPath is set to '{configured}' (a relative value is "
            f"taken from the working tree root), so Git runs hooks from there"
        )
    return (
        f"{where} and ignores the post-commit ingest and pre-commit secret scan "
        f"installed in the vault's .git/hooks/. From the new vault, override it locally "
        f"(`git config --local core.hooksPath .git/hooks`) or integrate the hooks in that "
        f"directory yourself; `schist doctor` reports the state."
    )


def _warn_hooks_not_active(warning: str | None) -> None:
    if warning:
        print(f"Warning: {warning}", file=sys.stderr)


def _install_staging_tree(staging: Path, target: Path, display_path: str) -> None:
    """Atomically install a completed staging tree, cleaning staging on failure."""
    try:
        if target.exists():
            target.rmdir()
        os.rename(staging, target)
    except OSError as e:
        print(f"Error: failed to install vault at '{display_path}': {e}", file=sys.stderr)
        try:
            if staging.exists():
                shutil.rmtree(staging)
        except OSError as cleanup_err:
            print(
                f"Warning: could not clean up staging dir {staging}: {cleanup_err}\n"
                f"  Manual fix: rm -rf {staging}",
                file=sys.stderr,
            )
        sys.exit(1)


_HOOK_VERSION_LINE = re.compile(r"^# schist-hook-version:\s*(\S+)", re.MULTILINE)


def _hook_pinned(hook_path: Path) -> bool:
    """Return True iff the hook carries a `# schist-hook-version: pinned`
    marker — the opt-out signal users set on intentionally-customized hooks.
    """
    try:
        # errors="replace": the marker line is ASCII, so a stray non-UTF-8 byte
        # elsewhere in a customised hook must not hide it (an unreadable
        # opt-out would read as "not pinned" and the hook would be overwritten).
        text = hook_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    m = _HOOK_VERSION_LINE.search(text)
    return bool(m and m.group(1) == "pinned")


def _run_git_for_path(argv: list[str], timeout: float = 5) -> subprocess.CompletedProcess[str]:
    """See `git_ops.run_git_for_path` (#692)."""
    return git_ops.run_git_for_path(argv, timeout)


def hooks_reinstall(args, vault_path: str, db_path: str) -> None:
    """Re-write pre-commit and post-commit hooks from the canonical templates.

    Refreshes spokes that were init'd before HOOK_VERSION was bumped (issue
    #103). Hooks carrying `# schist-hook-version: pinned` are skipped unless
    `--force` is passed — that marker is the documented opt-out for users who
    intentionally customized their hook bodies.
    """
    target = Path(vault_path)
    if not (target / ".git").exists():
        print(f"Error: {vault_path} is not a git repository", file=sys.stderr)
        sys.exit(1)

    from .doctor import _effective_hooks_dir, _external_hooks_fix, _local_hooks_destination

    hooks_dir, _, error = _effective_hooks_dir(str(target))
    if error or hooks_dir is None:
        detail = error or "core.hooksPath is empty; Git runs no hooks"
        print(f"Error: cannot locate active hooks directory: {detail}", file=sys.stderr)
        sys.exit(1)
    if not _local_hooks_destination(target, hooks_dir):
        print(f"Error: refusing to install hooks outside the vault in {hooks_dir}. "
              + _external_hooks_fix(), file=sys.stderr)
        sys.exit(1)
    hooks_dir.mkdir(parents=True, exist_ok=True)
    force = getattr(args, "force", False)
    skipped = []
    written = []
    for name, body in (("pre-commit", PRE_COMMIT_HOOK), ("post-commit", POST_COMMIT_HOOK)):
        path = hooks_dir / name
        if not force and _hook_pinned(path):
            skipped.append(name)
            continue
        _atomic_write_hook(path, body)
        written.append(name)

    # Retrofit the .schist/ ignore onto spokes initialized before #309. New
    # spokes get this at init (_build_spoke_in_staging); existing spokes only
    # pass through here on upgrade, so this is their catch-up path. Idempotent.
    try:
        exclude_result = _run_git_for_path(
            ["git", "-C", str(target), "rev-parse", "--git-path", "info/exclude"]
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as e:
        print(f"Error: cannot locate Git info/exclude: {e}", file=sys.stderr)
        sys.exit(1)
    exclude_path = exclude_result.stdout.strip()
    if exclude_result.returncode != 0 or not exclude_path:
        detail = (exclude_result.stderr or exclude_result.stdout).strip()
        print(f"Error: cannot locate Git info/exclude: {detail}", file=sys.stderr)
        sys.exit(1)
    exclude = Path(exclude_path)
    if not exclude.is_absolute():
        exclude = target / exclude
    try:
        _ensure_ignore_lines(
            exclude,
            [".schist/", ".schist/spoke.yaml"],
            comment="schist runtime state + spoke config (never pushed to hub)",
        )
    except _InitError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    if written:
        print(f"Reinstalled hooks: {', '.join(written)} (template v{HOOK_VERSION})")
    for name in skipped:
        print(
            f"Skipped {name}: marked `# schist-hook-version: pinned`. "
            f"Pass --force to overwrite.",
            file=sys.stderr,
        )


def init_spoke(args, vault_path: str, db_path: str) -> None:
    """Initialize a spoke vault from hub via shallow clone + sparse checkout.

    Mirrors init_standalone's staging-dir + atomic-rename pattern so a
    half-initialized target dir never exists on disk. On failure, only the
    staging directory is touched and it is cleaned up before exit.
    """
    hub = args.hub
    scope = args.scope
    identity = args.identity

    if not hub:
        print("Error: --hub is required for spoke init", file=sys.stderr)
        sys.exit(1)
    if not scope:
        print("Error: --scope is required for spoke init", file=sys.stderr)
        sys.exit(1)
    if not identity:
        print("Error: --identity is required (or set SCHIST_IDENTITY)", file=sys.stderr)
        sys.exit(1)

    target = Path(vault_path).resolve()
    if target.exists() and any(target.iterdir()):
        print(
            f"Error: directory '{vault_path}' already exists and is not empty",
            file=sys.stderr,
        )
        sys.exit(1)

    # Stage in a sibling so the final os.rename is atomic (same FS).
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.parent / f".{target.name}.init-{os.getpid()}"
    if staging.exists():
        shutil.rmtree(staging)

    try:
        _build_spoke_in_staging(staging, hub, scope, identity)
    except (_InitError, OSError) as e:
        print(f"Error: {e}", file=sys.stderr)
        try:
            if staging.exists():
                shutil.rmtree(staging)
        except OSError as cleanup_err:
            print(
                f"Warning: could not clean up staging dir {staging}: {cleanup_err}\n"
                f"  Manual fix: rm -rf {staging}",
                file=sys.stderr,
            )
        sys.exit(1)

    # Atomic rename: either target points at a complete spoke, or nothing.
    _install_staging_tree(staging, target, vault_path)
    _warn_hooks_not_active(_inactive_hooks_warning(target))

    # Rebuild SQLite index against the final path (best-effort post-rename).
    # If this step fails the spoke is still usable; user can re-run rebuild.
    _rebuild_index(str(target), db_path)

    file_count = sum(
        1 for d in git_ops.scope_dirs(scope, str(target)) for _ in (target / d).rglob("*.md")
    )
    print(f"Spoke initialized: identity={identity} scope={scope} ({file_count} files)")


def _build_spoke_in_staging(
    staging: Path,
    hub: str,
    scope: str,
    identity: str,
) -> None:
    """Build the spoke working-tree repo entirely inside `staging`.

    Mirrors `_build_standalone_in_staging` for the spoke flavor: clone,
    sparse-checkout, write spoke.yaml, write .git/info/exclude, install
    hooks. Raises `_InitError` with a descriptive message on any failure;
    caller is responsible for cleaning up `staging`.

    SQLite rebuild is intentionally NOT in this helper — it runs against
    the final vault path AFTER the atomic rename so `db_path` (set by the
    caller against the user-visible vault path) doesn't need rewriting.
    """
    print(f"Cloning from {hub}...")
    ok, output = git_ops.clone_shallow(hub, str(staging))
    if not ok:
        raise _InitError(f"clone failed: {output}")

    print(f"Setting up sparse checkout for scope '{scope}'...")
    ok, output = git_ops.setup_sparse_checkout(str(staging), scope)
    if not ok:
        raise _InitError(f"sparse checkout failed: {output}")

    config = SpokeConfig(hub=hub, identity=identity, scope=scope)
    save_spoke_config(str(staging), config)

    # Ignore the whole .schist/ runtime dir (SQLite index, WAL siblings), not
    # just spoke.yaml — otherwise `git status` shows the DB as untracked and a
    # broad `git add` can push it to the hub (#309). The explicit spoke.yaml
    # line is kept for clarity (it also documents WHY the dir is excluded).
    _ensure_ignore_lines(
        staging / ".git" / "info" / "exclude",
        [".schist/", ".schist/spoke.yaml"],
        comment="schist runtime state + spoke config (never pushed to hub)",
    )

    _install_local_hooks(str(staging))


def _ensure_ignore_lines(path: Path, lines: list[str], comment: str | None = None) -> None:
    """Append each of `lines` to an ignore-style file unless already present.

    Idempotent: re-running init (or a future re-init/repair path) never
    duplicates entries (#309). Creates the file — and parent dirs — if missing;
    preserves any user-added content.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raw = b""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in raw:
        # UTF-16 (a PowerShell redirect writes it): appending ASCII lines would
        # corrupt the tail, and git ignores such a file anyway.
        raise _InitError(
            f"{path} is not UTF-8 text (UTF-16 or binary); not appending to it. "
            "Re-save it as UTF-8 and re-run."
        )
    # errors="replace": the file is only appended to, never rewritten, so a
    # byte that is not UTF-8 costs a comparison, not the user's content.
    existing = raw.decode("utf-8", errors="replace").splitlines()
    present = {line.strip() for line in existing}
    missing = [line for line in lines if line not in present]
    if not missing:
        return
    with open(path, "a", encoding="utf-8") as f:
        if existing and existing[-1].strip():
            f.write("\n")
        if comment:
            f.write(f"# {comment}\n")
        for line in missing:
            f.write(f"{line}\n")


def _run_git_cleanup(vault_path: str, args: list[str]) -> subprocess.CompletedProcess[str]:
    """Run a git state-cleanup command with a bounded wait (#321).

    `rebase --abort` / `merge --abort` hit the same index/worktree locks that
    stall every other git call on NFS, and an unbounded wait here hangs the
    whole sync with no error. A timeout is reported as a failed
    CompletedProcess so the callers' existing returncode/stderr handling
    (fallback to `rebase --quit`, then the manual-fix message) still applies —
    the same shape the #320 fallbacks use.
    """
    argv = ["git", *args]
    try:
        return subprocess.run(
            argv,
            cwd=vault_path,
            capture_output=True,
            # Explicit UTF-8, not the locale's: git emits UTF-8 paths, and a
            # latin-1 locale would decode them to mojibake with no U+FFFD for
            # the hint's guard to see. Cleanup runs on the way to sys.exit(1),
            # so undecodable bytes must not raise over the real error (#689).
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            argv,
            returncode=124,
            stdout="",
            stderr=f"git {' '.join(args)} timed out after 30s (NFS stall or a live git process?)",
        )


def _rebase_sentinel_hint(vault_path: str) -> str:
    """Where the rebase sentinels live, for the manual-fix message.

    A gitfile-format vault (`--separate-git-dir`, linked worktree) has no
    `<vault>/.git/rebase-merge`; Git knows the real directory, so ask it. If
    even that fails, say how to find it rather than name a path that may not
    exist.
    """
    try:
        resolved = _run_git_cleanup(vault_path, ["rev-parse", "--absolute-git-dir"])
    except OSError:
        # This runs on the way to sys.exit(1); a hint must never replace the
        # real error with a traceback.
        resolved = None
    git_dir = resolved.stdout.strip() if resolved is not None and resolved.returncode == 0 else ""
    # U+FFFD means git's output was not UTF-8, so the decoded path is not the
    # real one: never print an `rm -rf` for a path we could not read faithfully.
    if git_dir and "\ufffd" not in git_dir:
        return f"rm -rf {shlex.quote(git_dir + '/rebase-merge')} {shlex.quote(git_dir + '/rebase-apply')}"
    return (
        "remove rebase-merge and rebase-apply from the vault's git directory "
        "(`git rev-parse --absolute-git-dir` prints it)"
    )


def _cleanup_rebase_state(vault_path: str) -> None:
    print("Aborting leftover rebase state...", file=sys.stderr)
    abort = _run_git_cleanup(vault_path, ["rebase", "--abort"])
    if abort.returncode == 0:
        return

    # --abort can fail if the rebase is in a weird state (e.g. git is
    # still running, a stale index.lock, or an orphan rebase-merge without a
    # HEAD ref). Try --quit, which drops rebase state without restoring HEAD.
    stash_probe_ok, stash_before = git_ops._stash_ref(vault_path)
    quit_result = _run_git_cleanup(vault_path, ["rebase", "--quit"])
    if quit_result.returncode == 0:
        # A rebase interrupted during an autostash pull holds the user's
        # edits; --quit does not re-apply them but stores them in the stash
        # list. Say so and stop, so this is the last thing on stderr (where
        # the push sentinel and sync_status read the failure) rather than a
        # later, unrelated error with the edits never mentioned.
        stash_after_ok, stash_after = git_ops._stash_ref(vault_path)
        if stash_probe_ok and stash_after_ok and stash_after and stash_after != stash_before:
            print(
                "Error: an interrupted autostash pull left rebase state that "
                "`rebase --abort` could not clear, so it was dropped with "
                "`rebase --quit`. Your uncommitted edits were NOT re-applied: "
                f"they are saved in the git stash ({stash_after[:12]}). HEAD is "
                "detached where the rebase stopped. To recover: `git checkout "
                "<your branch>` (it still points where the pull started), then "
                f"`git stash apply {stash_after[:12]}`, and sync again.\n"
                f"  rebase --abort: {abort.stderr.strip()}",
                file=sys.stderr,
            )
            sys.exit(1)
        return

    print(
        "Error: could not clear rebase state automatically.\n"
        f"  rebase --abort: {abort.stderr.strip()}\n"
        f"  rebase --quit:  {quit_result.stderr.strip()}\n"
        f"  Manual fix: {_rebase_sentinel_hint(vault_path)}",
        file=sys.stderr,
    )
    sys.exit(1)


def _cleanup_merge_state(vault_path: str) -> None:
    print("Aborting leftover merge state...", file=sys.stderr)
    abort = _run_git_cleanup(vault_path, ["merge", "--abort"])
    if abort.returncode == 0:
        return

    print(
        "Error: could not clear merge state automatically.\n"
        f"  merge --abort: {abort.stderr.strip()}\n"
        "  Manual fix: inspect git status, resolve or abort the merge manually, then rerun sync.",
        file=sys.stderr,
    )
    sys.exit(1)


def _cleanup_stale_index_lock(git_dir: Path) -> None:
    lock_path = git_dir / "index.lock"
    if not lock_path.exists():
        return
    print("Removing stale git index.lock...", file=sys.stderr)
    try:
        lock_path.unlink()
    except OSError as e:
        print(
            f"Error: could not remove stale {lock_path} automatically.\n"
            f"  {e}\n"
            f"  Manual fix: ensure no git process is running, then remove {lock_path}.",
            file=sys.stderr,
        )
        sys.exit(1)


def _operation_state_dir(vault_path: str) -> Path:
    """The git directory that holds rebase/merge state for this vault."""
    git_dir = Path(vault_path) / ".git"
    if git_dir.is_file():
        # Linked worktrees and --separate-git-dir vaults store a pointer here.
        # Ask Git for the private git directory rather than parsing the file.
        try:
            resolved = _run_git_for_path(
                ["git", "-C", vault_path, "rev-parse", "--absolute-git-dir"]
            )
        except (subprocess.TimeoutExpired, OSError) as e:
            print(f"Error: cannot locate Git operation state: {e}", file=sys.stderr)
            sys.exit(1)
        if resolved.returncode != 0 or not resolved.stdout.strip():
            detail = (resolved.stderr or resolved.stdout).strip()
            print(f"Error: cannot locate Git operation state: {detail}", file=sys.stderr)
            sys.exit(1)
        git_dir = Path(resolved.stdout.strip())
    return git_dir


def _rebase_state_present(git_dir: Path) -> bool:
    return any((git_dir / d).exists() for d in ("rebase-merge", "rebase-apply"))


def cleanup_stale_git_state(vault_path: str, *, force: bool, uses_index: bool = True,
                            skip_rebase: bool = False) -> None:
    """Clear stale git operation sentinels before sync.

    Rebase state is always cleaned because a killed `sync pull` leaves the
    spoke permanently unusable until it is removed. Merge and index-lock cleanup
    are gated behind --force: merge abort can touch the worktree, and lock files
    should only be removed as an explicit recovery action. Under --force, remove
    index.lock before aborting a merge so Git gets a fair chance to restore the
    worktree. Never drop MERGE_* sentinels after abort failure; that can hide
    unresolved merge content from later status/staging checks.

    uses_index=False (`sync push --no-commit`) skips the index.lock gate: a
    push that never stages or commits does not need the index, and the lock
    is then usually a live MCP commit that must be neither refused nor removed.

    skip_rebase=True leaves rebase state alone. A caller that does not hold
    the vault write lock must pass it (#724): rebase state can appear after
    the caller looked, from a `sync pull` that holds the lock for its whole
    rebase, and aborting that live rebase would wreck the pull.
    """
    git_dir = _operation_state_dir(vault_path)
    if not skip_rebase and _rebase_state_present(git_dir):
        _cleanup_rebase_state(vault_path)

    merge_present = (git_dir / "MERGE_HEAD").exists()
    index_lock_present = uses_index and (git_dir / "index.lock").exists()
    if index_lock_present:
        if not force:
            print(
                "Error: git index.lock present. Run `schist sync --force` after "
                "confirming no git process is active.",
                file=sys.stderr,
            )
            sys.exit(1)
        _cleanup_stale_index_lock(git_dir)

    if merge_present:
        if not force:
            print(
                "Error: merge in progress. Run `schist sync --force` after "
                "confirming no manual merge is active.",
                file=sys.stderr,
            )
            sys.exit(1)
        _cleanup_merge_state(vault_path)


def _force_enabled(args) -> bool:
    return getattr(args, "force", False) is True


def _no_commit_enabled(args) -> bool:
    return getattr(args, "no_commit", False) is True


def _commit_only_enabled(args) -> bool:
    return getattr(args, "commit_only", False) is True


def classify_pull_failure(output: str) -> str:
    """The recovery branch for a failed pull, in the order sync_pull uses."""
    # First: the pull succeeded and only re-applying the user's autostashed
    # edits conflicted. That output says "conflicts", so the loose conflict
    # test below would print the REBASE-conflict recovery guide for a rebase
    # that completed. Producer-owned prefix, so file content cannot spoof it.
    if output.startswith(git_ops.PULL_AUTOSTASH_CONFLICT_PREFIX):
        return "autostash-conflict"
    if output.startswith(git_ops.PULL_NO_RESPONSE_PREFIX):
        return "timeout"
    if "CONFLICT" in output or "conflict" in output.lower():
        return "conflict"
    if _SHELL_REFUSAL_RE.search(output):
        return "shell-refusal"
    if _is_network_error(output):
        return "network"
    return "other"


def _fetch_before_pull(vault_path: str) -> tuple[bool, str, "str | None"]:
    """Fetch origin/<branch> outside the vault write lock (#724), so the hub's
    latency (up to the 60 s cap on an unreachable hub) never holds the lock
    every MCP write waits on. Returns (ok, output, branch fetched); a
    failure's output is classified like a failed pull's. An unknown branch
    skips the fetch and returns ok: the rebase step then reports the
    detached HEAD."""
    branch = git_ops.current_branch(vault_path)
    if not branch:
        return True, "", None
    ok, output = git_ops.fetch_origin(vault_path, branch)
    return ok, output, branch


# `sync pull --lock-timeout` gave up waiting for the vault write lock. Same
# value as `lock hold`'s timeout exit (EX_TEMPFAIL): nothing was changed.
PULL_LOCK_BUSY_EXIT = 75


def _lock_timeout(args) -> "float | None":
    """--lock-timeout in seconds, or None (wait as long as it takes). A
    MagicMock args, or one built without the flag, reads as None."""
    value = getattr(args, "lock_timeout", None)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _enter_pull_lock(stack: contextlib.ExitStack, vault_path: str, args) -> None:
    """Take the vault write lock for a pull step, or skip the pull.

    The MCP server's pre-read pull runs under a 5 s kill (#724). Waiting on
    the lock past --lock-timeout and then starting a rebase would let that
    kill land mid-rebase, so a busy lock ends the pull before anything is
    touched."""
    try:
        stack.enter_context(git_ops.vault_write_lock(vault_path, timeout=_lock_timeout(args)))
    except git_ops.VaultLockTimeout as e:
        print(f"Skipped pull: the vault write lock is busy (held by {e.holder}); "
              "nothing was changed.", file=sys.stderr)
        sys.exit(PULL_LOCK_BUSY_EXIT)


def _load_spoke_config_or_exit(vault_path: str) -> SpokeConfig:
    try:
        return load_spoke_config(vault_path)
    except SpokeConfigError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


def sync_pull(args, vault_path: str, db_path: str) -> None:
    """Pull updates from hub and rebuild SQLite index."""
    if not is_spoke(vault_path):
        print("Error: not a spoke vault (missing .schist/spoke.yaml)", file=sys.stderr)
        sys.exit(1)

    config = _load_spoke_config_or_exit(vault_path)
    print(f"Pulling from hub as {config.identity}...")

    # A killed pull leaves its rebase behind, with HEAD detached, so the
    # branch to fetch cannot be read until that state is cleared. Clearing it
    # needs the lock: the state may instead be another pull's live rebase.
    if _rebase_state_present(_operation_state_dir(vault_path)):
        with contextlib.ExitStack() as stack:
            _enter_pull_lock(stack, vault_path, args)
            cleanup_stale_git_state(vault_path, force=_force_enabled(args))

    # The network step runs without the lock; only the local rebase onto the
    # fetched origin/<branch> holds it (#724). A failed fetch is reported
    # below exactly like a failed pull.
    ok, output, fetched_branch = _fetch_before_pull(vault_path)
    if ok:
        # Opt-in only: `getattr(...) is True` so a caller that never set the
        # flag (or a MagicMock args) cannot turn an implicit pull into a
        # stash. The implicit call keeps its original one-argument shape.
        with contextlib.ExitStack() as stack:
            _enter_pull_lock(stack, vault_path, args)
            cleanup_stale_git_state(vault_path, force=_force_enabled(args))
            if getattr(args, "autostash", False) is True:
                ok, output = git_ops.rebase_onto_fetched(
                    vault_path, autostash=True, fetched_branch=fetched_branch)
            else:
                ok, output = git_ops.rebase_onto_fetched(
                    vault_path, fetched_branch=fetched_branch)
    if not ok:
        def _unreachable(*, tree_certain: bool = True) -> None:
            # Parity with sync_push (#567): pull had no network branch at all,
            # so an unreachable hub printed a generic "pull failed" and every
            # downstream consumer — the launchd daily-health classifier
            # included — had to guess. Guessing defaulted to "probably a
            # rebase conflict", which sent the user hunting a conflict that
            # never existed. Refused vs unreachable is the axis that matters:
            # the hub never answered, so there is nothing to resolve.
            if tree_certain:
                print("Hub unreachable — no changes pulled. Retry when network is "
                      "available.", file=sys.stderr)
            else:
                # pull_rebase's abort ALSO timed out, so the rebase may be
                # half-applied. Claiming "no changes pulled" here would be the
                # same unestablished assertion this whole branch exists to
                # remove; the next sync's cleanup_stale_git_state clears the
                # leftover state before retrying.
                print("Hub unreachable, and the rebase could not be aborted — the "
                      "working tree may be mid-rebase. Re-run `schist sync pull` "
                      "when the network is back; it clears leftover rebase state "
                      "first.", file=sys.stderr)
            print(f"  Detail: {output}", file=sys.stderr)

        # ORDER MATTERS, and these tests are not interchangeable (#571/#652).
        #
        # The timeout marker goes FIRST. pull_rebase aborts the rebase before
        # returning, so after a timeout there is no conflict left to resolve —
        # but #567 started attaching the child's partial output to that
        # message, and if the pull had reached a conflict before it hung, that
        # text now contains "CONFLICT". Testing conflict first therefore
        # printed the whole INSPECT / MANUAL REBASE / RE-CLONE recovery guide
        # for a tree that had already been restored. It was safe by accident
        # before #567 only because the timeout message carried no content.
        # The marker is producer-owned and line-anchored, so no file content
        # can spoof it.
        #
        # _is_network_error still goes LAST of the three, but the reason has
        # changed and the comment that used to stand here no longer described
        # the code (#598). Its markers WERE a bare "connection", a bare
        # "timed out" and a word-bounded \bport\b, so a conflict in a file
        # named "...port-forwarding-timed-connection.md" satisfied all three
        # and this ordering was the only thing containing it. #584 (PR #592)
        # narrowed those to real transport phrasings, and the marker match is
        # now confined to producer-owned lines, so vault content cannot reach
        # this branch on its own. The ordering is defence in depth now, not
        # the primary guard — keep it anyway: a conflict and a dead network
        # can co-occur, and the conflict is the one with a recovery procedure
        # the user has to see.
        branch = classify_pull_failure(output)
        if branch == "autostash-conflict":
            # HEAD did move, so the index should follow it before we report —
            # but the run still fails: the user's edits now live only in the
            # stash, and a zero exit would let the caller (`sync pull
            # --autostash`, sync_retry) carry on without anyone being told
            # where they went. Not rebuilt while the tree still has unmerged
            # entries (a reset that was refused or failed): that would index
            # conflict-marked files.
            if git_ops.has_unmerged_entries(vault_path) is False:
                _rebuild_index(vault_path, db_path)
            print(f"Error: {output}", file=sys.stderr)
            sys.exit(1)
        if branch == "timeout":
            _unreachable(
                tree_certain=git_ops.PULL_ABORT_FAILED_MARKER not in output)
        elif branch == "conflict":
            # The abort marker has to be read on THIS branch too (#613). #571
            # added that check one branch up, where the pull itself timed out,
            # and left this one asserting the abort succeeded unconditionally
            # — but `pull_rebase` attempts the same bounded abort on its
            # ordinary `returncode != 0` path, appends the same marker when it
            # stalls, and returns git's own output. That output does not start
            # with PULL_NO_RESPONSE_PREFIX, so it lands here, and a genuine
            # conflict whose abort hit an NFS stall or a stale lock was told
            # "Local state is unchanged".
            #
            # It stays on THIS branch rather than being routed to
            # `_unreachable`: the hub answered, so nothing here is unreachable,
            # and the conflict is real and has a recovery procedure the user
            # still needs. Only the claim about the tree changes.
            _print_conflict_recovery(
                vault_path, config, output,
                tree_restored=git_ops.PULL_ABORT_FAILED_MARKER not in output)
        elif branch == "shell-refusal":
            # Same gap as sync_push (#597): a forced-command refusal happens
            # at the SSH layer before git-upload-pack starts, so it is
            # equally reachable from a pull as from a push, and the hub
            # answer here is exactly as unfixable from the spoke side. Tested
            # before _is_network_error for the same reason non-fast-forward
            # is tested before it on the push side — "Could not read from
            # remote repository" alone matches no transport marker, but
            # ordering the refusal check first keeps it that way even if one
            # is later added that would.
            print(f"Hub refused connection — check authorized_keys on the hub:\n{output}",
                  file=sys.stderr)
        elif branch == "network":
            _unreachable()
        else:
            print(f"Error: pull failed — {output}", file=sys.stderr)
        sys.exit(1)

    # Rebuild index
    _rebuild_index(vault_path, db_path)
    print(f"Pull complete. Index rebuilt.")


_CONFLICT_RE = re.compile(r"CONFLICT \([^)]+\): Merge conflict in (.+)")


def _extract_conflicting_files(git_output: str) -> list[str]:
    """Parse git rebase output for `CONFLICT (content): Merge conflict in <path>`
    lines. Returns the list of conflicting file paths, in order of appearance,
    deduplicated. Returns an empty list if no conflicts were matched (e.g. the
    failure was a delete-modify conflict that git phrases differently)."""
    seen: set[str] = set()
    files: list[str] = []
    for line in git_output.splitlines():
        match = _CONFLICT_RE.match(line.strip())
        if match:
            path = match.group(1).strip()
            if path not in seen:
                seen.add(path)
                files.append(path)
    return files


def _print_conflict_recovery(
    vault_path: str, config: SpokeConfig, git_output: str,
    *, tree_restored: bool = True,
) -> None:
    """Render the pull-conflict error block with concrete recovery steps.

    `pull_rebase` in git_ops.py auto-aborts the failed rebase, so ORDINARILY
    the local working tree is already back to pre-pull state by the time we
    land here. The user's work is NOT lost — they just couldn't automatically
    absorb the hub's changes. This message tells them that explicitly and
    gives three concrete recovery paths sized from safest to most-hands-on.

    `tree_restored=False` when that abort ALSO timed out (#613). The rebase may
    be half-applied, so the caller must not let this function assert otherwise
    — it is the same unestablished claim the `_unreachable` branch already
    stopped making for its own timeout path in #571. The recovery options below
    all assume no rebase is in progress (option 2 would abort with "rebase in
    progress"), so in that state the block leads with clearing the leftover
    state instead of with reassurance."""
    conflicts = _extract_conflicting_files(git_output)

    if tree_restored:
        print(
            "Error: pull failed with conflicts. Local state is unchanged "
            "(the rebase was auto-aborted).",
            file=sys.stderr,
        )
    else:
        print(
            "Error: pull failed with conflicts, AND the rebase could not be "
            "aborted — the working tree may be mid-rebase, so local state is "
            "NOT guaranteed unchanged.",
            file=sys.stderr,
        )
        print("", file=sys.stderr)
        print("  0. CLEAR the leftover rebase state first — the options below "
              "assume no rebase is in progress:", file=sys.stderr)
        print(f"       git -C {vault_path} rebase --abort", file=sys.stderr)
        print("       # or re-run `schist sync pull`, which clears it before "
              "retrying", file=sys.stderr)
    if conflicts:
        print("", file=sys.stderr)
        print("Conflicting files:", file=sys.stderr)
        for f in conflicts:
            print(f"  {f}", file=sys.stderr)
    print("", file=sys.stderr)
    print(
        "The hub has commits that touch the same lines as your local work. "
        "Recovery options:",
        file=sys.stderr,
    )
    print("", file=sys.stderr)
    print("  1. INSPECT what's on the hub first:", file=sys.stderr)
    print(f"       git -C {vault_path} fetch origin", file=sys.stderr)
    print(f"       git -C {vault_path} log HEAD..origin/main --oneline", file=sys.stderr)
    print("", file=sys.stderr)
    print("  2. MANUAL REBASE (advanced — resolve conflicts yourself):", file=sys.stderr)
    print(
        f"       git -C {vault_path} fetch origin && "
        f"git -C {vault_path} rebase origin/main",
        file=sys.stderr,
    )
    print(
        "       # edit conflicting files, git add <files>, git rebase --continue",
        file=sys.stderr,
    )
    print(f"       schist sync pull   # rebuild index", file=sys.stderr)
    print("", file=sys.stderr)
    print(
        "  3. RE-CLONE (safest — your local changes must already be pushed):",
        file=sys.stderr,
    )
    print(f"       schist sync push              # push first if you have any", file=sys.stderr)
    print(f"       rm -rf {vault_path}", file=sys.stderr)
    print(
        f"       schist init --spoke --hub {config.hub} "
        f"--scope {config.scope} --identity {config.identity}",
        file=sys.stderr,
    )


# Lowercased stderr substrings that indicate the push failed to REACH the hub
# (DNS, TCP/ssh transport, HTTP transport, network timeouts). A bare `fatal:`
# prefix is NOT network evidence — git stamps it on purely local failures too
# (invalid refspec, detached HEAD, shallow-update rejection), and claiming
# "Hub unreachable" for those sends the user debugging the wrong layer (#321).
# Each marker names a TRANSPORT failure specifically. Two of these used to be
# bare — "connection" and "timed out" — plus a lone word-bounded \bport\b, and
# any of the three alone was sufficient. That made the classifier steerable by
# vault CONTENT: a conflict in `notes/port-forwarding-timed-connection.md`
# satisfied all three, and only sync_pull's conflict-first ordering kept it
# from being reported as a dead network (#584; the looseness e6a1a36 said was
# "tracked separately"). Narrowing to the real phrasings is the fix at the
# level of the RULE — the ordering below is now defence in depth rather than
# the only thing standing between a filename and a wrong diagnosis (#535/#537).
#
# `unable to access` is deliberately NOT here. It is git's generic HTTP
# wrapper, stamped on 401/403/404 as readily as on a dead socket, so it
# classified an AUTH failure as "Hub unreachable" — the same misdiagnosis in
# the other direction. Nothing is lost by dropping it: git always pairs it
# with the underlying curl reason, and those reasons are enumerated here.
#
# WHERE these are matched is now part of the rule, not an afterthought: see
# `_TRANSPORT_PRODUCER_LINE_RE` below. Every entry is matched only on a line
# a transport PRODUCER wrote, which is what lets ordinary-English phrasings
# like "broken pipe" live here at all.
_NETWORK_ERROR_MARKERS = (
    "could not resolve",                     # DNS (curl and ssh phrasings)
    "temporary failure in name resolution",  # DNS (getaddrinfo)
    "failed to connect",                     # curl
    "couldn't connect",                      # curl
    "connection refused",                    # was the bare "connection"
    "connection reset",
    "connection closed",
    "connection timed out",
    "operation timed out",                   # was the bare "timed out"
    "recv failure",                          # curl mid-transfer transport drop
    "send failure",
    "empty reply from server",
    "network is unreachable",
    "no route to host",
    # Present in MCP's TRANSPORT_PATTERNS since before #592 and never ported
    # here, so the two sides disagreed on the same git stderr (#605/#606).
    "broken pipe",                # git pack-write drop; ssh packet_write_wait
    "the remote end hung up",     # connection dropped mid-transfer
    "early eof",                  # remote closed before the full pack
    "kex_exchange_identification",  # ssh key exchange closed by the server
)

# The markers above are matched ONLY within a line that a transport producer
# wrote. That restriction is the rule #584 established, applied structurally
# instead of phrasing by phrasing.
#
# Every marker is ordinary enough to be a FILENAME, and filenames reach this
# classifier: the hub echoes offending paths into its rejections, and git
# relays local failures with the paths attached. So before this, a dirty
# worktree whose blocking file was `notes/recv failure.md` produced
#
#     error: Your local changes to the following files would be overwritten
#     by rebase:
#         notes/recv failure.md
#
# and `"recv failure" in output.lower()` reported a dead network for a purely
# local problem — #584's defect surviving inside #584's own fix, and pointing
# the worse way. Narrowing each phrase individually is the treadmill that
# produced #601/#604/#605/#606; requiring a producer-owned line START is the
# rule that ends it, and it is why the four MCP phrasings above could simply
# be added rather than each given its own bespoke shape.
#
# `error:` is deliberately absent from the prefix list: git writes it for
# local faults, and a ref name it quotes ("cannot lock ref
# 'refs/heads/connection reset'") would steer exactly like a filename.
#
# The optional `Detail:` lead is this module's OWN wrapper
# (`print(f"  Detail: {output}", file=sys.stderr)`, sync_push/sync_pull), not
# adversary content — it only matters to a downstream re-classification of
# the printed/captured text (e.g. MCP's classifyPushFailure reading
# `.schist/last-sync-error` or a live `schist sync push` capture), since
# _is_network_error itself always runs on raw `output` before this wrapper is
# applied. Kept anchored the same way as MCP's mirror (tools.ts) purely for
# parity: a producer TOKEN must still follow immediately, so this doesn't
# widen the filename-steering surface beyond the pre-existing `remote` prefix
# risk (#617).
_TRANSPORT_PRODUCER_LINE_RE = re.compile(
    r"^(?:\s*Detail:\s*)?(?:ssh|curl|fatal|remote|packet_write_wait"
    r"|kex_exchange_identification|connection closed by remote host)\b[^\n]*",
    re.MULTILINE | re.IGNORECASE)

# ssh names the host and port when its transport fails ("ssh: connect to host
# pi port 22: ..."). Matching that whole SHAPE rather than a lone \bport\b
# keeps a file called `port-22-notes.md` out of this branch while still
# catching ssh tail phrasings not enumerated above.
# ssh uses TWO phrasings: "ssh: connect to host pi port 22: ..." at connect
# time, and "packet_write_wait: Connection to pi port 22: Broken pipe" when an
# established connection drops mid-transfer. Only the first was covered, so a
# mid-transfer SSH drop printed "Error: pull failed" and sent the user to
# debug git rather than the network (#601).
_NETWORK_CONNECT_RE = re.compile(
    r"conn(?:ect to host|ection to) \S+ port \d+", re.IGNORECASE)


def _is_network_error(output: str) -> bool:
    """Heuristic: does this git stderr describe a network failure?"""
    if _is_wrapper_timeout(output):
        return True
    producer_text = "\n".join(
        _TRANSPORT_PRODUCER_LINE_RE.findall(output)).lower()
    return (
        any(marker in producer_text for marker in _NETWORK_ERROR_MARKERS)
        or bool(_NETWORK_CONNECT_RE.search(producer_text))
    )


# Our OWN timeout banners, from git_ops. These carry no transport evidence:
# the wrapper killed the child before it could explain itself, and on a down
# VPN ssh's connect timeout (~75s on macOS) outlives our cap, so ssh never
# reaches its own "Operation timed out" line (#567). A timeout still means we
# got NO ANSWER from the hub, which is the unreachable side of the sync-gating
# axis rather than the refused side — so they stay classified, but via the
# producer's own token at LINE START, which no vault content can spoof. Before
# #584 they landed here only by accident, on the bare "timed out" substring.
_WRAPPER_TIMEOUT_PREFIXES = (
    git_ops.PULL_NO_RESPONSE_PREFIX,
    git_ops.PUSH_NO_RESPONSE_PREFIX,
)


def _is_wrapper_timeout(output: str) -> bool:
    """Did OUR wrapper time out, as opposed to git reporting a transport error?"""
    return output.lstrip().startswith(_WRAPPER_TIMEOUT_PREFIXES)


# Push refusals split into two kinds with OPPOSITE remedies, and until #593
# `sync_push` read both as the ACL one on a bare "rejected" substring —
# unchanged since #10. git's ordinary non-fast-forward output always contains
# `! [rejected]`, and its hint text says "rejected" again, so a clone that was
# merely behind was announced as `Push rejected by hub:` and sent the user to
# change hub ACLs for something only `schist sync pull` fixes.
#
# Both matchers anchor on tokens the PRODUCER owns, per #535/#537:
#
#   * `remote:` at line start is git's own marking of text that came back over
#     the wire from the hub. Local git never prefixes its own diagnostics with
#     it, so `remote: REJECTED:` is the hub's verdict and nothing local — no
#     branch name, no path in a vault file — can forge it.
#   * `! [remote rejected]` is git's wording for "the REMOTE declined this",
#     which is a different string from the `! [rejected]` it prints after its
#     own local fast-forward check. Keeping them apart is the whole fix.
#
# Verified against real `git push` output on git 2.50 rather than hand-written
# stubs, which is the gap #541 names.
_ACL_REJECTION_RE = re.compile(
    r"^\s*remote:\s*REJECTED:", re.MULTILINE)
_REMOTE_DECLINED_RE = re.compile(
    r"^\s*!\s*\[remote rejected\]", re.MULTILINE)

# classifyPushFailure in mcp-server/src/tools.ts already made this
# distinction — the CLI is the half that never got it — and the branch ORDER
# here matches it deliberately. The token MATCHING does not: tools.ts tests
# `text.includes("updates were rejected")` and the two parentheticals as bare
# substrings against combined output, which the filepath-echo described below
# steers exactly as it steered this regex's first draft. There it is worse
# than a wrong header, because a `non-fast-forward` verdict is what triggers
# #500's auto-recovery, so a crafted filename aims a pull-rebase-push loop at
# a refusal that can never succeed. Filed separately rather than fixed here.
#
# Nothing ENFORCES the alignment either — no fixture covers push-failure
# classification (#543/#594) — so this comment is the only link between them;
# the shared fixture lands with the #594 half, where both consumers can be
# written at once.
#
# Both alternatives are anchored at LINE START, and that anchoring is the
# whole point rather than tidiness. The hub echoes the offending FILEPATH
# verbatim into its rejection (`format_rejection` in pre_receive.py), and git
# relays it, so vault filenames reach this matcher. A note committed as
# `notes/updates were rejected.md` made a genuine ACL refusal match the
# free-floating tokens this regex first shipped with — and since the
# non-fast-forward branch is tested first, it routed the user to
# `schist sync pull` for something only a scope grant fixes. That is the same
# defect this commit exists to remove, re-introduced by the fix and pointing
# the worse way: a steerable substring that OPENS a gate (#593).
#
# git prefixes every line that came from the remote with `remote: `, so a
# line that BEGINS with `!` or `hint:` is git's own and cannot be forged by
# anything the hub prints or any path inside the vault. The `(fetch first)` /
# `(non-fast-forward)` parentheticals are dropped as separate alternatives:
# they only ever appear ON the `! [rejected]` line, which is already matched,
# and free-floating they were steerable by a filename too.
_NON_FAST_FORWARD_RE = re.compile(
    r"^\s*!\s*\[rejected\]"
    r"|^\s*hint:.*updates were rejected",
    re.MULTILINE | re.IGNORECASE)

# #511's forced command refuses BEFORE receive-pack starts — wrong repo,
# wrong verb, interactive shell, unparseable authorized_keys entry — so there
# is no pre-receive, no hook, and no "declined" wrapper to catch it. The spoke
# sees only "schist-shell: <reason>" plus git's generic "Could not read from
# remote repository.", which matches no transport pattern either, so the
# clearest possible refusal fell through to a local-failure message telling
# the user to debug their own clone for something only a hub-side
# authorized_keys fix resolves (#597/#599). Matches mcp-server/src/tools.ts's
# SHELL_REFUSAL_RE. The negative lookahead excludes "failed to exec": an
# execvp OSError (hub_shell.py:182) is a hub-side operational fault, not an
# authorization decision.
_SHELL_REFUSAL_RE = re.compile(r"^schist-shell: (?!failed to exec )", re.MULTILINE)


def _is_acl_rejection(output: str) -> bool:
    """Did the HUB refuse this push (pre-receive declined), as opposed to git
    refusing it locally because the clone is behind?

    `pre-receive hook declined` is git's wrapper around EVERY hook refusal, so
    it catches verdicts whose wording pre_receive.py may change — matching
    isAclRejection in mcp-server/src/tools.ts.
    """
    return bool(_ACL_REJECTION_RE.search(output)
                or _REMOTE_DECLINED_RE.search(output)
                or _SHELL_REFUSAL_RE.search(output)
                or "pre-receive hook declined" in output.lower())


def _is_non_fast_forward(output: str) -> bool:
    """Was the push refused because the hub has commits we do not have?

    Fixed on the spoke with `schist sync pull` — never with a scope grant.
    """
    return bool(_NON_FAST_FORWARD_RE.search(output))


# The branch ORDER, as a value rather than as control flow, so the shared
# parity corpus can assert it (#617).
#
# The individual predicates above are each steerable on their own, and
# `_is_network_error` provably is: the hub echoes the offending FILEPATH onto
# its `remote:` lines, `remote` is a transport producer prefix, so a note
# committed as `notes/broken pipe.md` makes `_is_network_error` return True on
# a pure ACL refusal. What makes the user's answer correct anyway is that this
# order tests the refusal branches FIRST — ordering is the only guard, which
# is precisely why it has to be pinned rather than assumed.
#
# schema/transport-classification-parity.json asserted the two sides at
# different altitudes before this existed: `mcp_class` against MCP's whole
# `classifyPushFailure`, but `network` against this module's bare
# `_is_network_error`. So no case could express "the predicate matches and the
# verdict is still ACL", and the ordering the correctness depends on had no
# test on this side at all.
_PUSH_FAILURE_BRANCHES = ("non-fast-forward", "hub-transient", "hub-inspection", "acl", "network", "other")

# The hub's own ERROR lines (pre_receive.py): it timed out diffing the push,
# or could not read its vault.yaml or the branch it serves. It refuses the
# push but says the fault is on the hub and a retry may land it, unlike a
# REJECTED line. Read only before the content refusal header, where only the
# hub writes: inside the refusal a hub before #813 printed a refused
# directory unescaped, so a newline in its name could forge one of these.
# Mirrors HUB_TRANSIENT_RE and hubReasonText in mcp-server/src/tools.ts.
_HUB_TRANSIENT_RE = re.compile(
    r"^\s*remote:\s*ERROR: (?:timed out diffing|the hub could not read)\b", re.MULTILINE)
_CONTENT_REFUSAL_HEADER_RE = re.compile(r"^\s*remote:\s*REJECTED: push contains\b", re.MULTILINE)


_HUB_DIFF_ERROR_RE = re.compile(r"^remote:[ \t]+ERROR: failed to diff\b", re.MULTILINE)


def _hub_reasons(output: str) -> str:
    header = _CONTENT_REFUSAL_HEADER_RE.search(output)
    return output[:header.start()] if header else output


PUSH_DIVERGENCE_HEADER = "Push rejected — the hub has commits this clone does not."
# Printed above git's output for the hub-transient branch;
# schema/transport-classification-parity.json pins what the MCP server sees.
HUB_TRANSIENT_HEADER = ("The hub could not finish checking the push and asks for a retry — "
                        "changes saved locally. Push again later; if it keeps failing, the hub "
                        "admin should look at the hub.")


def classify_push_failure(output: str) -> str:
    """Which branch `sync_push` takes for a failed push.

    Returns one of `_PUSH_FAILURE_BRANCHES`. Mirrors the CLASS taxonomy of
    classifyPushFailure in mcp-server/src/tools.ts (`acl` is its
    `acl-rejected`, `network` its `transport`). The order here is
    non-fast-forward, hub-transient, hub-inspection, acl, network. Both sides test
    non-fast-forward and hub-transient before acl; the MCP server tests
    hub-transient (its `transport` for the hub's ERROR lines) before
    non-fast-forward, the reverse of this order. That difference cannot
    change a verdict for the CLI's push of its one branch, which never
    forces: git refuses a non-fast-forward on the spoke before sending, so
    the hook that writes the hub's ERROR lines never runs for one.
    """
    if _is_non_fast_forward(output):
        return "non-fast-forward"
    # Before ACL: git wraps the hub's ERROR in the same "(pre-receive hook
    # declined)" line as a refusal, which _is_acl_rejection matches.
    reasons = _hub_reasons(output)
    if _HUB_TRANSIENT_RE.search(reasons):
        return "hub-transient"
    if _HUB_DIFF_ERROR_RE.search(reasons):
        return "hub-inspection"
    if _is_acl_rejection(output):
        return "acl"
    if _is_network_error(output):
        return "network"
    return "other"


# Mirror of SYNC_ERROR_SENTINEL in mcp-server/src/tools.ts. The MCP server
# writes this file when a background push fails and REFUSES every subsequent
# vault write while it exists (blockWriteIfSyncDirty → SYNC_DIRTY). Until #560
# only the MCP server ever cleared it, so a push that succeeded from any other
# process — `schist sync push` in a terminal, or the out-of-band launchd
# watcher that exists precisely to cover a sandboxed MCP client that cannot
# spawn/exec — left the vault write-blocked forever. Recovery lived only in the
# component whose inability to push wrote the sentinel in the first place.
SYNC_ERROR_SENTINEL = ".schist/last-sync-error"


def _sentinel_mtime_ns(vault_path: str) -> int | None:
    """mtime of the sync-error sentinel, or None when absent/unreadable."""
    try:
        return (Path(vault_path) / SYNC_ERROR_SENTINEL).stat().st_mtime_ns
    except OSError:
        return None


def _clear_sync_error_if_unchanged(vault_path: str, original_mtime_ns: int | None) -> bool:
    """Delete the sync-error sentinel iff it is the same file we saw at entry.

    Semantics mirror clearSyncErrorIfUnchanged in mcp-server/src/tools.ts,
    deliberately including its stat-then-unlink window: a sentinel written
    between the stat and the unlink is destroyed. Diverging here to "fix" that
    would put the two implementations of one contract out of step, which is
    the failure mode that keeps costing us (see the one-sided-parity ladder in
    #454/#473). `original_mtime_ns is None` means there was nothing to clear
    at entry, so a sentinel appearing DURING this push (a concurrent writer
    reporting a genuinely new failure) is never removed.
    """
    if original_mtime_ns is None:
        return False
    sentinel = Path(vault_path) / SYNC_ERROR_SENTINEL
    try:
        if sentinel.stat().st_mtime_ns != original_mtime_ns:
            return False
        sentinel.unlink()
        return True
    except OSError:
        return False


def sync_push(args, vault_path: str, db_path: str) -> None:
    """Push local changes to hub."""
    if not is_spoke(vault_path):
        print("Error: not a spoke vault (missing .schist/spoke.yaml)", file=sys.stderr)
        sys.exit(1)

    config = _load_spoke_config_or_exit(vault_path)
    no_commit = _no_commit_enabled(args)
    if (no_commit and not _force_enabled(args)
            and not _rebase_state_present(_operation_state_dir(vault_path))):
        # Background push (#724) with no rebase state: cleanup aborts
        # nothing, so this common path stays lock-free. Rebase state, by
        # contrast, may belong to a live `sync pull`, which holds the lock for
        # its whole rebase; aborting it requires the lock, and the cleanup
        # re-checks the state once the lock is held.
        cleanup_stale_git_state(vault_path, force=False, uses_index=False, skip_rebase=True)
    else:
        with git_ops.vault_write_lock(vault_path):
            cleanup_stale_git_state(vault_path, force=_force_enabled(args),
                                    uses_index=not no_commit)

    # Snapshot the sentinel BEFORE doing any work, so a failure another process
    # records while this push runs is never mistaken for the one we recovered
    # from. See _clear_sync_error_if_unchanged.
    sentinel_mtime_ns = _sentinel_mtime_ns(vault_path)

    # Auto-commit if there are uncommitted changes. The ignore guard runs
    # even when git sees nothing to commit: `git status --porcelain` omits
    # ignored files, so a spoke whose ONLY change is .gitignore-suppressed
    # would otherwise no-op here forever — the permanent silent-drop corner
    # of #361 (stage_scope_files reports the actual error). Junk-allowlisted
    # ignored files (#388) don't trigger the block — [0] is the blocking
    # (non-junk) partition; junk never syncs by design, so there is nothing
    # to commit for it.
    #
    # --no-commit (#724): the MCP server's background push. The server commits
    # every write itself, so there is nothing of its own to stage, and staging
    # here took the index lock out from under the server's next write (#719).
    # Uncommitted files wait for an explicit `schist sync push` or sync_retry;
    # sync_status reports them (clean_working_tree).
    if no_commit:
        if git_ops.has_uncommitted_changes(vault_path):
            print("Left uncommitted changes in place (--no-commit); "
                  "`schist sync push` commits them.")
    elif git_ops.has_uncommitted_changes(vault_path) or git_ops.ignored_scope_files(
        vault_path, config.scope
    )[0]:
        # Explicit sync collects every in-scope change. Hold the vault lock
        # from staging through commit so ordinary writes cannot interleave.
        with git_ops.vault_write_lock(vault_path):
            # Before staging, for landed_via_concurrent_commit below.
            head_before_stage = git_ops._head_sha(vault_path)
            ok, output = git_ops.stage_scope_files(vault_path, config.scope)
            if not ok:
                print(f"Error: failed to stage scope '{config.scope}': {output}", file=sys.stderr)
                sys.exit(1)
            for line in output.splitlines():
                if line.startswith(git_ops.STAGE_WARNING_PREFIXES):
                    # Junk-allowlisted ignored files (#388), or a directory
                    # outside the sparse cone, were skipped: surface each
                    # one-line warning but keep syncing.
                    print(f"Warning: {line}", file=sys.stderr)

            # Count staged files
            import subprocess

            try:
                # -z: without it git quotes and octal-escapes a non-ASCII path
                # (`"research/caf\303\251.md"`, quotes included), and that
                # string handed back to `git add --` matches nothing (#694).
                # Bytes, so a name that is not valid UTF-8 round-trips too.
                result = subprocess.run(
                    ["git", "diff", "--cached", "--name-only", "-z"],
                    cwd=vault_path, capture_output=True, timeout=30,
                )
            except subprocess.TimeoutExpired:
                # #314 review: the sixth unbounded git call in this hot path.
                # Bail like a stage failure — the staged files stay staged and
                # the next push attempt picks them up.
                print("Error: git diff --cached timed out after 30s (NFS stall?)", file=sys.stderr)
                sys.exit(1)
            if result.returncode != 0:
                # Same swallow as has_uncommitted_changes had (#467): on a
                # non-zero exit stdout is empty, so `staged` came out [] and
                # the commit branch was skipped — a hard git failure reported
                # as "Nothing to push" with exit 0. Fail loudly instead; the
                # files stay staged for the next attempt.
                err = (result.stderr or b"").decode("utf-8", "replace").strip() or f"exit {result.returncode}"
                print(f"Error: git diff --cached failed: {err}", file=sys.stderr)
                sys.exit(1)
            staged = [os.fsdecode(f) for f in result.stdout.split(b"\0") if f]
            n = len(staged)

            stray = git_ops.paths_outside_scope(vault_path, config.scope, staged)
            if stray:
                # commit() no longer re-adds by name (#696), so nothing else
                # would stop these reaching a local commit the hub rejects on
                # every later push. They stay staged: `git restore --staged`.
                shown = ", ".join(stray[:10]) + (f" (+{len(stray) - 10} more)" if len(stray) > 10 else "")
                print(
                    f"Error: staged path(s) outside scope '{config.scope}': {shown}. "
                    f"Unstage them (`git restore --staged -- <path>`) and rerun sync.",
                    file=sys.stderr,
                )
                sys.exit(1)

            if n > 0:
                msg = f"sync({config.identity}): {n} file{'s' if n != 1 else ''}"
                # What we are about to commit, path by path; a staged deletion
                # is absent from the index and recorded as None.
                idx = git_ops.index_entries(vault_path, staged)
                staged_entries = None if idx is None else {p: idx.get(p) for p in staged}
                # Already staged by stage_scope_files above: re-adding by name fails for a
                # staged deletion ("pathspec did not match", #696).
                ok, output = git_ops.commit(vault_path, msg, stage=False)
                if not ok and staged_entries is not None and git_ops.landed_via_concurrent_commit(
                    vault_path, head_before_stage, staged_entries
                ):
                    # The MCP server committed while we held only the CLI lock,
                    # and its commit swept our staged paths. Nothing is lost:
                    # push what is on the branch instead of failing (and
                    # writing a sentinel that blocks every later MCP write).
                    print("Staged files were already committed by a concurrent write; pushing.")
                elif not ok:
                    print(f"Error: commit failed: {output}", file=sys.stderr)
                    sys.exit(1)
                else:
                    if output.startswith(git_ops.HOOK_STALL_WARNING_PREFIX):
                        # The commit landed despite the stalled hook (#364) — warn
                        # and continue to the push; exiting here (the old False path)
                        # stranded an already-landed commit unpushed.
                        print(f"Warning: {output}", file=sys.stderr)
                    print(f"Committed {n} file{'s' if n != 1 else ''}")

    # A local-only explicit sync leaves the push sentinel for the next push.
    if _commit_only_enabled(args):
        return

    # Push
    if not git_ops.has_unpushed_commits(vault_path):
        print("Nothing to push — local is up to date with hub.")
        # Being level with the hub IS the recovered state, and it is the shape
        # the deadlock actually took: an out-of-band push (the launchd watcher)
        # landed the commits, then every later `sync push` no-op'd here and
        # left the sentinel — and the vault write-blocked — untouched.
        if _clear_sync_error_if_unchanged(vault_path, sentinel_mtime_ns):
            print("Cleared stale sync-error sentinel (spoke is level with hub).")
        return

    print(f"Pushing as {config.identity}...")
    ok, output = git_ops.push(vault_path)
    if not ok:
        # ORDER MATTERS: non-fast-forward is tested first, as it is before
        # acl in classifyPushFailure in mcp-server/src/tools.ts (see
        # classify_push_failure for where the two orders differ). git emits
        # its "Updates were rejected because…" hint block only for a stale
        # ref, and a hub refusal carries no such hint, so this cannot steal a
        # genuine ACL case — while testing it first stops a shared word in the
        # surrounding output from stealing a divergence (#593).
        #
        # The order itself lives in classify_push_failure so the shared parity
        # corpus can assert it; there is deliberately no second copy here to
        # drift from it (#617).
        branch = classify_push_failure(output)
        if branch == "non-fast-forward":
            # NOT an ACL problem, and not fixable on the hub: the hub simply
            # has commits we do not. Name the remedy the user can actually run.
            print(f"{PUSH_DIVERGENCE_HEADER}\n"
                  "Run `schist sync pull` to rebase onto them, then push again.",
                  file=sys.stderr)
            print(f"  Detail: {output}", file=sys.stderr)
        elif branch == "hub-transient":
            # git's output on lines of its own, unindented: the MCP server
            # classifies this stderr, and reads the hub's `remote: ERROR:`
            # line only at line start.
            print(f"{HUB_TRANSIENT_HEADER}\n{output}", file=sys.stderr)
        elif branch == "hub-inspection":
            print(f"The hub could not inspect the changes. Check the hub repository before retrying the push.\n{output}", file=sys.stderr)
        elif branch == "acl":
            print(f"Push rejected by hub:\n{output}", file=sys.stderr)
        elif branch == "network":
            print("Hub unreachable — changes saved locally. Push when network available.", file=sys.stderr)
            print(f"  Detail: {output}", file=sys.stderr)
        else:
            # Local failure (bad refspec, detached HEAD, repo corruption, ...):
            # the real stderr is the diagnosis — put it front and center (#321).
            print(f"Push failed:\n{output}", file=sys.stderr)
        sys.exit(1)

    print("Pushed to hub.")
    if _clear_sync_error_if_unchanged(vault_path, sentinel_mtime_ns):
        print("Cleared sync-error sentinel (push succeeded).")


def init_hub(args, hub_path: str) -> None:
    """Initialize a bare hub repo with a seeded vault.yaml and pre-receive hook.

    Creates: <hub_path> (bare repo), <hub_path>/hooks/pre-receive (ACL enforcer),
    and an initial commit containing vault.yaml on the main branch.

    Builds everything in a sibling staging directory and atomically renames on
    success. If any step fails, only the staging directory is touched — the
    final hub_path never exists in a half-initialized state, and retries after
    failure always work cleanly.
    """
    name = getattr(args, "name", None)
    participants = list(getattr(args, "participant", None) or [])

    if not name:
        print("Error: --name is required for hub init", file=sys.stderr)
        sys.exit(1)
    if not participants:
        print("Error: at least one --participant is required", file=sys.stderr)
        sys.exit(1)

    hub = Path(hub_path).resolve()
    if hub.exists() and any(hub.iterdir()):
        print(f"Error: hub path '{hub_path}' already exists and is not empty", file=sys.stderr)
        sys.exit(1)

    # Build vault.yaml data and validate before touching the filesystem.
    vault_data = _build_seed_vault(name, participants)
    try:
        parse_vault_data(vault_data)
    except ACLError as e:
        print(f"Error: generated vault.yaml failed validation: {e}", file=sys.stderr)
        sys.exit(1)

    # Stage in a sibling directory so the final os.rename is atomic (same FS).
    # The staging name uses PID to avoid collisions with concurrent inits.
    hub.parent.mkdir(parents=True, exist_ok=True)
    staging = hub.parent / f".{hub.name}.init-{os.getpid()}"
    if staging.exists():
        shutil.rmtree(staging)

    try:
        _build_hub_in_staging(staging, hub, vault_data, participants, name)
    except (_InitError, OSError) as e:
        # OSError catches filesystem failures (permission denied, disk full,
        # etc.) raised by staging.mkdir() or any subsequent write so the user
        # gets a clean "Error: ..." line instead of a raw traceback.
        print(f"Error: {e}", file=sys.stderr)
        # Best-effort staging cleanup. If it fails, surface the path so the
        # user can remove it manually — but the final hub_path is untouched.
        try:
            if staging.exists():
                shutil.rmtree(staging)
        except OSError as cleanup_err:
            print(
                f"Warning: could not clean up staging dir {staging}: {cleanup_err}\n"
                f"  Manual fix: rm -rf {staging}",
                file=sys.stderr,
            )
        sys.exit(1)

    # Atomic rename: either hub_path points at a complete bare repo, or it
    # doesn't exist at all. No half-initialized intermediate state.
    _install_staging_tree(staging, hub, hub_path)

    print(f"Hub initialized at {hub_path}")
    print(f"  participants: {', '.join(participants)}")
    print()
    print("Next steps:")
    print(f"  1. Edit {hub_path}/hooks/pre-receive's environment if needed")
    print("  2. Pin each spoke's SSH key to its identity:")
    print(f"     schist hub key add <participant> --key-file <pubkey.pub> --hub-path {hub_path}")
    print("     (then set security.require_pinned_identity: true in vault.yaml)")
    print("  3. On each spoke, run: schist init --spoke --hub <url> --scope <scope> --identity <name>")
    print("  4. Review and extend vault.yaml by cloning, editing, and pushing.")


def _build_hub_in_staging(
    staging: Path,
    final_hub: Path,
    vault_data: dict,
    participants: list[str],
    name: str,
) -> None:
    """Build the bare repo + hook + seed commit entirely inside `staging`.

    Raises _InitError with a descriptive message on any failure. The caller
    is responsible for cleaning up `staging`.
    """
    # 1. Create bare repo at the staging path
    staging.mkdir(parents=True)
    # Every subprocess in the init paths is bounded (#371, same sweep as
    # #314/#345): on NFS-mounted targets these calls otherwise block
    # indefinitely with no output and no Ctrl-C-able foreground child, and
    # the staged partial build is never cleaned up because the caller's
    # except clause is never reached.
    try:
        result = subprocess.run(
            ["git", "init", "--bare", "--initial-branch=main", str(staging)],
            capture_output=True, encoding="utf-8", errors="replace", timeout=60,
        )
    except subprocess.TimeoutExpired:
        raise _InitError("git init --bare timed out after 60s (NFS stall?)")
    if result.returncode != 0:
        raise _InitError(f"git init --bare failed: {result.stderr.strip()}")

    # 2. Install pre-receive hook
    hook_path = staging / "hooks" / "pre-receive"
    hook_path.parent.mkdir(parents=True, exist_ok=True)
    hook_path.write_text(PRE_RECEIVE_HOOK, encoding="utf-8")
    hook_path.chmod(0o755)

    # 3. Sanity-check: schist must be importable for the hook to work at
    #    push time. This runs in the current shell's env, which may differ
    #    from the sshd env the hook actually runs under — warn, don't fail.
    # Bounded like every other init subprocess (#371). This check is
    # warn-don't-fail, so a hung python3 (network-mounted venv) degrades to
    # the same warning path instead of wedging the whole init.
    try:
        check = subprocess.run(
            ["python3", "-c", "import schist.pre_receive"],
            capture_output=True, encoding="utf-8", errors="replace", timeout=60,
        )
        check_failed = check.returncode != 0
    except subprocess.TimeoutExpired:
        check_failed = True
    if check_failed:
        print(
            "Warning: `python3 -c 'import schist.pre_receive'` failed on this host.\n"
            "  The pre-receive hook will reject all pushes until the schist\n"
            "  package is installed on the path that git-receive-pack uses\n"
            "  (check sshd/gitolite env, not just your interactive shell):\n"
            "  pip install -e <schist>/cli   (or: uv pip install --system -e <schist>/cli)",
            file=sys.stderr,
        )

    # 4. Seed the initial commit via a temp worktree next to staging, so its
    #    git push targets the bare via a same-filesystem absolute path.
    with tempfile.TemporaryDirectory(prefix="schist-hub-seed-") as tmp:
        seed = Path(tmp) / "seed"
        seed.mkdir()
        env = os.environ.copy()
        env.setdefault("GIT_AUTHOR_NAME", "schist")
        env.setdefault("GIT_AUTHOR_EMAIL", "schist@local")
        env.setdefault("GIT_COMMITTER_NAME", "schist")
        env.setdefault("GIT_COMMITTER_EMAIL", "schist@local")
        # Pre-receive identity check runs before ACL load — on the fresh bare
        # the ACL returns None (HEAD doesn't exist yet) and the push is
        # allowed, but identity must still be set. Use the first participant.
        env["SCHIST_IDENTITY"] = participants[0]

        def run(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess:
            # TimeoutExpired → _InitError so the caller's cleanup path runs;
            # the raw exception would escape init_hub's except clause (#371).
            # SEED_PUSH_TIMEOUT (not 60) for the push: hook-running tier, see
            # the constant. 60s here would turn a slow-but-working NFS init
            # into a deterministic hard failure where the step-3 probe
            # deliberately only warns.
            timeout = SEED_PUSH_TIMEOUT if cmd[:2] == ["git", "push"] else 60
            try:
                # Group-killable (#379): the seed push runs git-receive-pack
                # + the just-installed pre-receive hook as local children;
                # plain run(timeout=) killed only the push client and left
                # that chain orphaned on init timeout.
                return git_ops.run_group_killable(
                    cmd, cwd=cwd, env=env, timeout=timeout,
                )
            except subprocess.TimeoutExpired:
                raise _InitError(
                    f"{' '.join(cmd)} timed out after {timeout}s (NFS stall?)"
                )

        for cmd in (
            ["git", "init", "--initial-branch=main"],
            ["git", "remote", "add", "origin", str(staging)],
        ):
            r = run(cmd, seed)
            if r.returncode != 0:
                raise _InitError(f"{' '.join(cmd)} failed: {r.stderr.strip()}")

        (seed / "vault.yaml").write_text(
            yaml.dump(vault_data, default_flow_style=False, sort_keys=False),
            encoding="utf-8",
        )

        # Spokes clone this repo as their working tree, and their runtime
        # SQLite state lives under <spoke>/.schist/ — it must never be
        # committed or pushed (#309). Cone-mode sparse checkout always
        # materializes root-level files, so every spoke inherits this.
        (seed / ".gitignore").write_text(".schist/\n", encoding="utf-8")

        for cmd in (
            ["git", "add", "vault.yaml", ".gitignore"],
            ["git", "commit", "-m", f"init: seed vault {name}"],
            ["git", "push", "-u", "origin", "main"],
        ):
            r = run(cmd, seed)
            if r.returncode != 0:
                raise _InitError(f"{' '.join(cmd)} failed: {r.stderr.strip()}")


def _build_seed_vault(name: str, participants: list[str]) -> dict:
    """Construct a minimal valid vault.yaml data dict for the hub seed commit.

    Every participant gets `default_scope: global` and a content-axis write
    list. Authorship is recorded in note frontmatter via `source_agent`, not
    in directory placement — see schema/SCHEMA.md and ADR-002 in the vault.
    Hub operators can broaden specific participants (e.g. a privileged spoke
    that manages `shared/skills/`) by editing vault.yaml after init.
    """
    # Participant write-grants. Intentionally a subset of cli/schist/default.yaml's
    # directory list: `logs/` is infra-owned (rate-limit DB, audit records) and
    # `projects/` is per-installation, so neither is a default participant write
    # target. This is an ACL grant list, NOT the note-bearing-dirs list — the two
    # are semantically distinct and deliberately not coupled.
    content_axis_write = ["research", "concepts", "decisions", "notes", "ops", "papers"]

    participant_entries = [
        {"name": p, "type": "spoke", "default_scope": "global"}
        for p in participants
    ]
    access = {p: {"read": ["*"], "write": list(content_axis_write)} for p in participants}

    return {
        "vault_version": 1,
        "name": name,
        "scope_convention": "flat",
        "participants": participant_entries,
        "access": access,
    }


def init_standalone(args) -> None:
    """Initialize a local standalone vault with no hub or participants.

    Scaffolds: a git working repo at the target path with vault.yaml, empty
    notes/concepts/papers directories (each with .gitkeep), a .gitignore that
    excludes .schist/ (runtime SQLite state), and the post-commit + pre-commit
    hooks installed in .git/hooks/ (after the seed commit, so the hooks don't
    run on it).

    Mirrors init_hub's staging-dir + atomic rename pattern so a half-initialized
    target never exists on disk. On failure, only the staging directory is
    touched and it is cleaned up before exit.
    """
    path_arg = getattr(args, "path", None) or "."
    target = Path(path_arg).resolve()

    name = getattr(args, "name", None) or target.name
    identity = getattr(args, "identity", None) or "local"

    if not NAME_RE.match(identity):
        print(
            f"Error: --identity '{identity}' must match ^[a-z][a-z0-9-]*$",
            file=sys.stderr,
        )
        sys.exit(1)

    if target.exists() and any(target.iterdir()):
        print(
            f"Error: '{path_arg}' already exists and is not empty",
            file=sys.stderr,
        )
        sys.exit(1)

    # Build vault.yaml data and validate before touching the filesystem.
    vault_data = _build_standalone_vault(name, identity)
    try:
        parse_vault_data(vault_data)
    except ACLError as e:
        print(
            f"Error: generated vault.yaml failed validation: {e}",
            file=sys.stderr,
        )
        sys.exit(1)

    # Stage in a sibling directory so the final os.rename is atomic (same FS).
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.parent / f".{target.name}.init-{os.getpid()}"
    if staging.exists():
        shutil.rmtree(staging)

    try:
        _build_standalone_in_staging(staging, vault_data, name)
    except (_InitError, OSError) as e:
        # OSError catches filesystem failures (permission denied, disk full,
        # etc.) raised by staging.mkdir() or any subsequent write so the user
        # gets a clean "Error: ..." line instead of a raw traceback.
        print(f"Error: {e}", file=sys.stderr)
        try:
            if staging.exists():
                shutil.rmtree(staging)
        except OSError as cleanup_err:
            print(
                f"Warning: could not clean up staging dir {staging}: {cleanup_err}\n"
                f"  Manual fix: rm -rf {staging}",
                file=sys.stderr,
            )
        sys.exit(1)

    # Atomic rename: either target points at a complete vault, or it doesn't
    # exist at all.
    _install_staging_tree(staging, target, path_arg)
    _warn_hooks_not_active(_inactive_hooks_warning(target))

    print(f"Vault initialized at {target}")
    print()
    print("Next steps:")
    print(f"  1. export SCHIST_VAULT_PATH={target}")
    print(f"  2. schist add --title 'My first note'")
    print(f"  3. Set SCHIST_INGEST_SCRIPT for post-commit ingest, or install schist-ingest on PATH.")


def _build_standalone_in_staging(
    staging: Path,
    vault_data: dict,
    name: str,
) -> None:
    """Build the standalone working-tree repo entirely inside `staging`.

    Raises _InitError with a descriptive message on any failure. The caller is
    responsible for cleaning up `staging`.
    """
    staging.mkdir(parents=True)

    # Bounded like the hub-init subprocesses (#371): an NFS stall here hung
    # `schist init` forever with the partial staging dir never cleaned up.
    try:
        result = subprocess.run(
            ["git", "init", "--initial-branch=main", str(staging)],
            capture_output=True, encoding="utf-8", errors="replace", timeout=60,
        )
    except subprocess.TimeoutExpired:
        raise _InitError("git init timed out after 60s (NFS stall?)")
    if result.returncode != 0:
        raise _InitError(f"git init failed: {result.stderr.strip()}")

    # Scaffold empty content dirs with .gitkeep sentinels so they survive the
    # initial commit even though git doesn't track empty directories.
    for d in ("notes", "concepts", "papers"):
        sub = staging / d
        sub.mkdir()
        (sub / ".gitkeep").write_text("", encoding="utf-8")

    # Runtime SQLite state lives under .schist/ and must never be committed.
    (staging / ".gitignore").write_text(".schist/\n", encoding="utf-8")

    (staging / "vault.yaml").write_text(
        yaml.dump(vault_data, default_flow_style=False, sort_keys=False),
        encoding="utf-8",
    )

    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "schist")
    env.setdefault("GIT_AUTHOR_EMAIL", "schist@local")
    env.setdefault("GIT_COMMITTER_NAME", "schist")
    env.setdefault("GIT_COMMITTER_EMAIL", "schist@local")

    def run(cmd: list[str]) -> subprocess.CompletedProcess:
        # TimeoutExpired → _InitError so init_standalone's cleanup runs (#371).
        try:
            return subprocess.run(
                cmd, cwd=staging, env=env, capture_output=True, encoding="utf-8", errors="replace",
                timeout=60,
            )
        except subprocess.TimeoutExpired:
            raise _InitError(f"{' '.join(cmd)} timed out after 60s (NFS stall?)")

    # Seed commit runs BEFORE installing hooks so the commit is unaffected by
    # the pre-commit secret scanner (benign here, but keeps intent explicit).
    for cmd in (
        ["git", "add", "."],
        ["git", "commit", "-m", f"init: scaffold standalone vault {name}"],
    ):
        r = run(cmd)
        if r.returncode != 0:
            raise _InitError(f"{' '.join(cmd)} failed: {r.stderr.strip()}")

    _install_local_hooks(staging)


def _build_standalone_vault(name: str, identity: str) -> dict:
    """Construct a minimal valid vault.yaml data dict for a standalone vault.

    Single-participant, single-agent, full-vault read+write. Kept separate from
    `_build_seed_vault` because the two diverge on participant type and ACL
    shape — parametrizing would hide the difference behind callbacks.
    """
    return {
        "vault_version": 1,
        "name": name,
        "scope_convention": "flat",
        "participants": [{
            "name": identity,
            "type": "agent",
            "default_scope": "global",
        }],
        "access": {identity: {"read": ["*"], "write": ["*"]}},
    }


def _print_mcp_config(args) -> None:
    """Print a ready-to-paste MCP server config. Does not create files."""
    import json as _json

    vault_path = args.vault or os.environ.get("SCHIST_VAULT_PATH")
    if not vault_path:
        print("Error: --vault or SCHIST_VAULT_PATH required for --print-mcp-config",
              file=sys.stderr)
        sys.exit(1)
    vault_path = os.path.abspath(vault_path)

    identity = getattr(args, "identity", None) or os.environ.get("SCHIST_IDENTITY", "")

    # Find the server's dist/index.js: a source checkout, else the npm
    # global install.
    mcp_path = getattr(args, "mcp_server_path", None)
    if not mcp_path:
        from schist.mcp_locate import find_mcp_server_entry
        mcp_path = find_mcp_server_entry()
    if not mcp_path:
        print("Error: cannot find the MCP server's dist/index.js, either in a source "
              "checkout or in a global `npm install -g @schist/mcp-server`. Install it, "
              "or pass --mcp-server-path.", file=sys.stderr)
        sys.exit(1)
    mcp_path = os.path.abspath(mcp_path)

    # Both env vars are needed: SCHIST_AGENT_ID gates MCP write tools (memory
    # ownership), SCHIST_IDENTITY is what the hub's pre-receive hook reads
    # when the MCP server's auto-push fires. Set both when an identity is
    # provided so the user doesn't have to discover the second one later.
    env = {"SCHIST_VAULT_PATH": vault_path}
    if identity:
        env["SCHIST_AGENT_ID"] = identity
        env["SCHIST_IDENTITY"] = identity

    fmt = getattr(args, "mcp_format", "claude")
    if fmt == "claude":
        # Claude Code stores user-scope MCP servers in ~/.claude.json (not the
        # ~/.claude/settings.json file that Claude Desktop uses). The CLI is
        # the supported way to register one — emit a copy-paste-runnable
        # `claude mcp add` command instead of raw JSON.
        # Shell-quote each value so paths/identities containing spaces or
        # metacharacters survive copy-paste-run (e.g. macOS
        # '~/Library/Application Support/...').
        env_flags = " ".join("-e " + shlex.quote(f"{k}={v}") for k, v in env.items())
        print("# Run to register schist with Claude Code (user scope):")
        print(f"claude mcp add --scope user schist {env_flags} -- node {shlex.quote(mcp_path)}")
        # Fallback for older Claude Code CLIs that predate `mcp add` /
        # `--scope` — emit a commented JSON block the user can hand-merge
        # under the top-level `mcpServers` key in ~/.claude.json. See #42.
        fallback = {
            "mcpServers": {
                "schist": {
                    "command": "node",
                    "args": [mcp_path],
                    "env": env,
                }
            }
        }
        print()
        print("# Fallback (older Claude Code without `mcp add`):")
        print("# merge under `mcpServers` in ~/.claude.json")
        for line in _json.dumps(fallback, indent=2).splitlines():
            print(f"# {line}")
    elif fmt == "opencode":
        # OpenCode V2 keeps servers under `mcp.servers`, runs each entry's
        # whole argv from one `command` list, and puts the server's
        # variables under `environment`. Its own CLI writes that shape, so
        # the copy-paste command is preferred — doctor (#851) validates the
        # result either way.
        # Shell-quote each value so paths/identities containing spaces or
        # metacharacters survive copy-paste-run.
        env_flags = " ".join(
            "--env " + shlex.quote(f"{k}={v}") for k, v in env.items())
        print("# Run to register schist with OpenCode (global):")
        print(f"opencode mcp add schist --global {env_flags} -- node {shlex.quote(mcp_path)}")
        fallback = {
            "mcp": {
                "servers": {
                    "schist": {
                        "type": "local",
                        "command": ["node", mcp_path],
                        "environment": env,
                    }
                }
            }
        }
        print()
        print("# Fallback (hand-merge instead of the command):")
        print("# merge under `mcp.servers` in ~/.config/opencode/opencode.json")
        for line in _json.dumps(fallback, indent=2).splitlines():
            print(f"# {line}")
    elif fmt == "cursor":
        config = {
            "mcpServers": {
                "schist": {
                    "command": "node",
                    "args": [mcp_path],
                    "env": env,
                }
            }
        }
        print("# Paste into .cursor/mcp.json in your project:")
        print(_json.dumps(config, indent=2))
    else:
        print(f"Error: unknown --format value '{fmt}'", file=sys.stderr)
        sys.exit(1)


def _dispatch_init(args) -> None:
    """Route `schist init` to the right mode based on arg combination.

    Three modes (mutually exclusive):
      - hub:        `--hub-path PATH` (optionally --name/--participant)
      - spoke:      `--spoke --hub URL --scope S --identity I`
      - standalone: no mode flags; optional positional <path>

    Centralizing the conflict matrix here also closes a pre-existing trap:
    `--hub URL` without `--spoke` used to fall through to a KeyError crash,
    and with standalone init added would silently run as standalone and drop
    the hub URL. Both are rejected up front.
    """
    if getattr(args, "print_mcp_config", False):
        _print_mcp_config(args)
        return
    hub_path = getattr(args, "hub_path", None)
    spoke = getattr(args, "spoke", False)
    hub_url = getattr(args, "hub", None)
    standalone_path = getattr(args, "path", None)

    # --scope-prefix is deprecated and ignored in every init mode (flat
    # convention has no per-participant scope prefix). Warn once here, before
    # dispatch, so spoke/standalone/hub all surface it consistently.
    if getattr(args, "scope_prefix", None) not in (None, _SCOPE_PREFIX_LEGACY_DEFAULT):
        print(
            "Warning: --scope-prefix is deprecated and has no effect. "
            "New vaults use scope_convention: flat; authorship is recorded in "
            "the source_agent frontmatter, not via per-participant directories.",
            file=sys.stderr,
        )

    if hub_path and spoke:
        print("Error: --hub-path and --spoke are mutually exclusive", file=sys.stderr)
        sys.exit(1)
    if hub_path and hub_url:
        print("Error: --hub-path and --hub are mutually exclusive (--hub is for spoke mode)", file=sys.stderr)
        sys.exit(1)
    if hub_url and not spoke:
        print("Error: --hub requires --spoke", file=sys.stderr)
        sys.exit(1)
    if standalone_path and (hub_path or spoke):
        print("Error: positional <path> is only valid for standalone init", file=sys.stderr)
        sys.exit(1)

    if hub_path:
        init_hub(args, hub_path)
        return

    if spoke:
        vault_path = args.vault or os.path.basename(hub_url or "vault").removesuffix(".git")
        db_path = args.db or os.path.join(vault_path, ".schist", "schist.db")
        init_spoke(args, vault_path, db_path)
        return

    # A typed --vault names the new vault, like the positional path: without
    # this, `schist init --vault T` (the form the docs use for every other
    # command) scaffolded the current directory and left T untouched.
    # SCHIST_VAULT_PATH alone does not, so a bare `schist init` still means
    # the current directory.
    if getattr(args, "vault_explicit", False) and args.vault:
        if standalone_path and Path(standalone_path).resolve() != Path(args.vault).resolve():
            print(f"Error: init got two vault paths, {standalone_path} and --vault {args.vault}; "
                  "give one", file=sys.stderr)
            sys.exit(1)
        args.path = args.vault

    init_standalone(args)


def _wal_siblings(db: Path) -> tuple[Path, Path]:
    """The -wal/-shm files SQLite pairs with `db` (WAL mode, see #254)."""
    return Path(f"{db}-wal"), Path(f"{db}-shm")


def _unlink_db_with_wal(db: Path) -> None:
    """Remove a SQLite DB together with any -wal/-shm siblings."""
    for p in (db, *_wal_siblings(db)):
        p.unlink(missing_ok=True)


def _move_db_with_wal(src: Path, dst: Path) -> None:
    """Rename a SQLite DB together with any -wal/-shm siblings, atomically.

    SQLite derives the WAL file name from the DB file name, so moving only
    the main file divorces it from its WAL. If a close-checkpoint was ever
    blocked (an MCP reader open at ingest-close time), the -wal holds the
    live data and the moved main file alone reads as EMPTY — and a stray
    -wal left at any path is silently replayed into whatever main DB later
    appears there. So the three names must move as a unit.

    rename() is per-file atomic but the group is not: if one rename fails
    partway (e.g. a transient NFS error on the HPC spokes this targets), a
    naive sequence would leave a half-moved set — the exact stray-wal state
    that causes silent corruption. So on any failure we roll every completed
    move back to `src` and re-raise, leaving the source set intact. The main
    file moves LAST and reverts FIRST, so a `-wal` never sits at a path whose
    main DB is absent except transiently within this function.
    """
    done: list[tuple[Path, Path]] = []
    try:
        for s, d in zip(_wal_siblings(src), _wal_siblings(dst)):
            if s.exists():
                s.rename(d)
                done.append((s, d))
        src.rename(dst)
    except OSError:
        for s, d in reversed(done):
            try:
                d.rename(s)
            except OSError:
                pass
        raise


def _discard_staging(staging: Path) -> None:
    """Remove a staging build and every sidecar ingest left beside it: the
    -wal/-shm files, the ingested-head stamp and the reindex lock file."""
    from .ingest import ingested_head_path, reindex_lock_path
    _unlink_db_with_wal(staging)
    for p in (ingested_head_path(str(staging)), reindex_lock_path(str(staging))):
        p.unlink(missing_ok=True)


def _adopt_staging_stamp(staging: Path, db: Path) -> None:
    """Make the live index's ingested-head stamp describe the staging build.

    ingest records the stamp beside the file it wrote, so it sits at
    `<staging>.ingested-head`. No staging stamp means ingest had no HEAD to
    record (no git, or an empty repo); the live stamp is then removed rather
    than left describing the previous index, because a stale stamp reads as a
    real commit and "no stamp" is the honest value. Best effort, like the
    stamp itself.
    """
    from .ingest import ingested_head_path
    src = ingested_head_path(str(staging))
    dst = ingested_head_path(str(db))
    try:
        if src.exists():
            os.replace(src, dst)
        else:
            dst.unlink(missing_ok=True)
    except OSError:
        pass


def _live_index_is_corrupt(db: Path) -> bool:
    """True only if `db` itself is corrupt or not a database.

    Probes the live file on its own (read-only `PRAGMA quick_check`) instead
    of trusting the exception that sent us here, which may have come from the
    staging side. sqlite3 raises a plain DatabaseError for SQLITE_CORRUPT and
    SQLITE_NOTADB and an OperationalError (a subclass) for I/O errors, a full
    disk, a missing column, locks and open failures, so the class of the
    probe's exception decides; no message matching.
    """
    import sqlite3
    try:
        conn = sqlite3.connect(
            Path(db).resolve().as_uri() + "?mode=ro", uri=True, timeout=5
        )
        try:
            rows = conn.execute("PRAGMA quick_check").fetchall()
        finally:
            conn.close()
    except sqlite3.OperationalError:
        return False
    except sqlite3.DatabaseError:
        return True
    return rows != [("ok",)]


def _rebuild_index(vault_path: str, db_path: str) -> None:
    """Rebuild the index with `reindex_lock` held across the backup move, the
    ingest and the restore, so no other rebuilder sees the index missing or
    half moved (#928)."""
    from .ingest import reindex_lock
    with reindex_lock(db_path):
        _rebuild_index_locked(vault_path, db_path)


def _rebuild_index_locked(vault_path: str, db_path: str) -> None:
    """Re-ingest from markdown into a staging DB, then swap it into place.

    Build-then-swap, not swap-then-build. The ingest writes to
    `schist.db.new` while the previous index stays queryable at `db_path`;
    only the final swap takes the live name offline, and that is two group
    renames with no I/O between them.

    This is what keeps readers honest. `reindex_lock` serializes rebuilders,
    but ordinary readers do not take it — the MCP server opens the DB
    read-only on every call — so while an in-place ingest ran they opened
    either a missing file or a schema-only DB. A missing file raises, but a
    schema-only DB answers every query with zero rows and no error, which is
    indistinguishable from "nothing matches": a vault-wide search quietly
    returned nothing for the length of the rebuild. Building off to one side
    removes the window rather than documenting it.

    A failed ingest now needs no restore: the live index was never moved, so
    there is nothing to put back. We drop the staging file and leave the
    previous index exactly where it was.

    `concept_aliases` is copied forward because it lives in schist.db but is
    not rebuilt from markdown. It is copied out of the live DB into staging
    before the swap, so the index is already complete when it becomes visible.

    All file moves and removals go through the WAL-aware helpers above; with
    the DB in WAL mode (#254) the -wal sibling can hold the entire index, so
    the three names must travel as a unit.
    """
    db = Path(db_path)
    staging = db.with_suffix(".db.new")
    backup = db.with_suffix(".db.bak")

    # Clear leftovers from an earlier crashed rebuild at both names: a stray
    # -wal is silently replayed into whatever main DB next appears beside it.
    _discard_staging(staging)
    _unlink_db_with_wal(backup)

    from .sqlite_query import _is_db_locked_error, _run_ingest

    try:
        # Keyed on the staging name, so this takes a second, uncontended
        # reindex_lock. Serialization against the commit-path ingest is
        # unaffected: the caller holds the db_path lock across the whole
        # rebuild, and that is the one every other writer contends for.
        _run_ingest(vault_path, str(staging))
    except Exception as e:
        _discard_staging(staging)
        if _is_db_locked_error(e):
            # Another writer owns the DB. Nothing of ours is in its way.
            print(
                f"Warning: index rebuild skipped — DB busy, another writer owns it: {e}",
                file=sys.stderr,
            )
        else:
            print(
                f"Warning: index rebuild failed; previous index left in place: {e}",
                file=sys.stderr,
            )
        return

    keep_backup = False
    if db.exists():
        import sqlite3
        try:
            _preserve_side_tables(db, staging)
        except sqlite3.DatabaseError as e:
            if _is_db_locked_error(e):
                # A live reader or writer holds the old index; it may be
                # perfectly good, so leave it alone and try again next time.
                _discard_staging(staging)
                print(
                    f"Warning: index rebuild skipped — previous index busy, "
                    f"could not carry concept aliases forward: {e}",
                    file=sys.stderr,
                )
                return
            if not _live_index_is_corrupt(db):
                # I/O error, full disk, a shape mismatch, a flaky mount: the
                # live index is probably fine and its concept aliases exist
                # nowhere else, so keep it and try again next time.
                _discard_staging(staging)
                print(
                    f"Warning: index rebuild skipped — could not carry concept "
                    f"aliases forward; previous index left in place: {e}",
                    file=sys.stderr,
                )
                return
            # The previous index is corrupt or not a database. Replacing it is
            # the point of a rebuild, so swap anyway. Its aliases cannot be
            # read; the old file is kept as .bak.<timestamp> (not removed
            # below) in case the classification was wrong.
            keep_backup = True
            print(
                f"Warning: previous index is corrupt ({e}); rebuilt without "
                f"its concept aliases.",
                file=sys.stderr,
            )

        try:
            _move_db_with_wal(db, backup)
        except OSError as e:
            # The move rolled itself back, so the previous index is intact at
            # db_path. Drop the staging build rather than leave it orphaned.
            _discard_staging(staging)
            print(f"Warning: index swap skipped (backup failed): {e}", file=sys.stderr)
            return

    try:
        _move_db_with_wal(staging, db)
    except OSError as e:
        # The swap rolled itself back, so the new index is still at the
        # staging name and db_path is empty. Put the previous one back.
        if backup.exists():
            try:
                _move_db_with_wal(backup, db)
            except OSError as restore_err:
                print(
                    f"Warning: index restore failed; last-good DB left at {backup}: {restore_err}",
                    file=sys.stderr,
                )
        _discard_staging(staging)
        print(f"Warning: index swap failed: {e}", file=sys.stderr)
        return

    # The stamp moves after the DB, deliberately. A crash between the two
    # leaves the new index beside the old stamp, which only triggers a false
    # "vault differs from recorded ingest" warning. The other order would
    # leave the new stamp beside the old index and let a strict build pass
    # freshness on an index that predates the stamped commit.
    _adopt_staging_stamp(staging, db)
    _discard_staging(staging)
    if keep_backup:
        import time
        kept = backup.with_name(f"{backup.name}.{time.strftime('%Y%m%dT%H%M%S')}")
        try:
            _move_db_with_wal(backup, kept)
            print(f"Previous index kept at {kept}", file=sys.stderr)
        except OSError:
            pass  # still at .bak; the next rebuild clears it
    else:
        _unlink_db_with_wal(backup)


# Side tables that live in schist.db but are not populated by ingest.py.
# Columns are hardcoded (rather than using `SELECT *`) so a schema evolution
# in `cli/schist/schema.sql` cannot silently misalign columns during the copy.
# If you add a column to any listed table, update this map too — `test_sync.py`
# has a guard test that asserts every table column is listed here.
_SIDE_TABLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "concept_aliases": (
        "duplicate_slug", "canonical_slug", "reason", "created_by", "created_at",
    ),
}


def _preserve_side_tables(backup: Path, new_db: Path) -> None:
    """Copy side-table rows from `backup` into `new_db`.

    Uses ATTACH DATABASE + INSERT OR IGNORE SELECT with explicit column lists
    so schema drift between backup and new DB can't cause column-order
    corruption. A missing table in the backup (older DB format) is skipped
    silently; any other sqlite3 error re-raises.
    """
    import sqlite3

    conn = sqlite3.connect(str(new_db))
    try:
        conn.execute("ATTACH DATABASE ? AS backup", (str(backup),))
        for table, cols in _SIDE_TABLE_COLUMNS.items():
            col_list = ", ".join(cols)
            try:
                conn.execute(
                    f"INSERT OR IGNORE INTO main.{table} ({col_list}) "
                    f"SELECT {col_list} FROM backup.{table}"
                )
            except sqlite3.OperationalError as e:
                if "no such table" not in str(e).lower():
                    raise
        # Prune aliases whose endpoints no longer exist in the freshly
        # rebuilt concepts table. The backup may carry dangling rows (e.g.
        # written before #198 FK enforcement, or orphaned when a concept was
        # later deleted); copying them forward unchanged would reintroduce the
        # dangling-FK rows that ingest.py prunes on the in-place commit path.
        # Mirror that DELETE here so the rebuild / spoke-pull path converges to
        # the same state and existing corruption is backfilled, not propagated.
        # See issue #213.
        try:
            conn.execute(
                """
                DELETE FROM concept_aliases
                WHERE duplicate_slug NOT IN (SELECT slug FROM concepts)
                   OR canonical_slug NOT IN (SELECT slug FROM concepts)
                """
            )
            # Mirror ingest.py's self-row sweep too (#490/#495): ingest runs
            # BEFORE this copy-back on the rebuild path, so pruning only there
            # would let a legacy backup reintroduce x→x rows every spoke pull
            # — the exact one-sided-parity ladder (#454) between the two
            # prune sites.
            conn.execute(
                "DELETE FROM concept_aliases WHERE duplicate_slug = canonical_slug"
            )
        except sqlite3.OperationalError as e:
            if "no such table" not in str(e).lower():
                raise
        conn.commit()
    finally:
        conn.close()
