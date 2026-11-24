# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""Git operations for vault commits."""

import fnmatch
import os
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
import signal
import subprocess
import threading

# Decode git's output as UTF-8 and never raise on bytes that are not. These
# calls sit on error paths whose output is only displayed or classified (a hub
# `remote:` line echoing a latin-1 filename); a UnicodeDecodeError there
# replaces the real rejection with a traceback (#692). Do NOT use this where the
# decoded string is fed back to git or to Path(): `replace` would corrupt it.
_GIT_TEXT = {"encoding": "utf-8", "errors": "replace"}


LOCK_FILENAME = "write.lock"
# The lock CLIs before #724 take, and the only one they take. For one release
# vault_write_lock also holds it, so an older CLI still on PATH somewhere (or
# an MCP server started before the upgrade, which shells out to one) stays
# excluded from new writers. Remove after the next release.
LEGACY_LOCK_FILENAME = "cli-write.lock"
_LEGACY_HOLDER = "unknown (an older schist CLI holding .schist/cli-write.lock)"
# Re-entry is per thread (#745): a per-thread depth count, keyed by the vault's
# realpath, plus one threading.Lock per key that a thread holds from before it
# opens write.lock until after it closes it, so the threads of one process take
# turns.
_held = threading.local()  # .depth: realpath -> re-entrancy depth, this thread
_thread_locks: dict = {}  # realpath -> threading.Lock
_thread_locks_guard = threading.Lock()


class VaultLockTimeout(Exception):
    def __init__(self, holder: str):
        super().__init__(f"vault write lock busy (held by {holder})")
        self.holder = holder


def _lock_path(vault_path: str, name: str = LOCK_FILENAME) -> str:
    return os.path.join(vault_path, '.schist', name)


def read_holder(vault_path: str) -> str:
    """The "host:pid" note in the lock file, or "unknown".

    Opens and closes write.lock, so it must only be called by a process that
    does NOT hold the lock (see vault_write_lock: on NFS, closing any fd on
    the file drops a lock this process holds)."""
    try:
        with open(_lock_path(vault_path), encoding='utf-8', errors='replace') as f:
            return f.read().strip() or "unknown"
    except OSError:
        return "unknown"


def _open_lock_file(lock_path: str) -> "tuple[int, bool]":
    """(fd, writable) for a lock file, creating it if needed."""
    import sys
    try:
        return os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644), True
    except PermissionError:
        # A second unix user on a shared vault can't O_RDWR a 0o644 lock
        # file owned by the first (/review finding). On a local filesystem
        # flock(2) grants LOCK_EX on ANY fd regardless of open mode, so
        # read-only is just as exclusive; fall back before failing. On NFS it
        # is not: the client emulates flock with a POSIX write lock, which
        # needs a writable fd, and _wait_for_flock reports that (#748).
        try:
            return os.open(lock_path, os.O_RDONLY), False
        except OSError as e:
            print(
                f'Error: cannot open the vault write lock {lock_path}: {e} — '
                f'fix its permissions (readable by every vault writer, and '
                f'writable by every writer if the vault is on NFS)',
                file=sys.stderr,
            )
            sys.exit(1)


def _thread_lock(key: str) -> threading.Lock:
    with _thread_locks_guard:
        return _thread_locks.setdefault(key, threading.Lock())


def _wait_for_thread_lock(lock: threading.Lock, timeout: "float | None", start: float) -> None:
    """Take the in-process lock, with the same timeout and wait notice as
    _wait_for_flock. Another thread of this process holds write.lock or is
    waiting for it, and may get it at any moment, so the holder is named
    without opening the file (see vault_write_lock)."""
    import socket
    import sys
    import time

    def holder():
        return (f"{socket.gethostname()}:{os.getpid()} "
                f"(another thread of this process, holding the lock or waiting for it)")

    if timeout is not None:
        # Lock.acquire raises OverflowError above TIMEOUT_MAX (about 292
        # years), where the flock wait accepts any timeout.
        left = min(max(0.0, timeout - (time.monotonic() - start)), threading.TIMEOUT_MAX)
        if not lock.acquire(timeout=left):
            raise VaultLockTimeout(holder())
        return
    if not lock.acquire(timeout=2):
        print(f'waiting for vault write lock (held by {holder()})…', file=sys.stderr)
        lock.acquire()


def _wait_for_flock(fd: int, timeout: "float | None", start: float, holder,
                    lock_path: str) -> None:
    """Take an exclusive flock on fd, polling. `holder()` names the current
    holder for the timeout error and the one-time wait notice; `timeout`
    counts from `start`, so two locks taken in turn share one budget.
    `lock_path` names the file in the error for an fd that cannot lock."""
    import errno
    import fcntl
    import sys
    import time

    delay = 0.05
    warned = False
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            waited = time.monotonic() - start
            if timeout is not None and waited >= timeout:
                raise VaultLockTimeout(holder())
            if timeout is None and not warned and waited >= 2:
                print(f'waiting for vault write lock (held by {holder()})…',
                      file=sys.stderr)
                warned = True
            time.sleep(delay)
            delay = min(delay * 2, 0.5)
        except OSError as e:
            if e.errno != errno.EBADF:
                raise
            # Only a read-only fd gets here (_open_lock_file's fallback):
            # on NFS, flock is a POSIX write lock and needs write access.
            print(
                f'Error: cannot lock the vault write lock {lock_path} through '
                f'a read-only file: on this filesystem (NFS, for example) '
                f'locking needs write access. Make it writable by every vault '
                f'writer, e.g. chgrp it to a group they all share and chmod g+w.',
                file=sys.stderr,
            )
            sys.exit(1)


@contextmanager
def vault_write_lock(vault_path: str, timeout: "float | None" = None):
    """Serialize vault writes across processes (#412, #419).

    Exclusive advisory flock on <vault>/.schist/write.lock. Two things
    need this serialization:
    - read-modify-writes: append_connection is read → insert → whole-file
      rewrite, so two unserialized `schist link` calls on the same source
      both read the same base content and the loser's edge silently
      vanishes (#412);
    - the shared index: explicit sync may stage all in-scope changes, so
      ordinary writers hold the lock across mutation, staging and commit.
    Lives here (not commands.py) because sync.py stages+commits too. The
    lock file sits under .schist/ (gitignored runtime state, like
    schist.db) and is never deleted — unlinking a flock'd path is a classic
    unlock-bypass race. flock is POSIX-only, like the rest of the
    deployment (Mac/Linux spokes, Pi hub).

    Every writer takes this lock, the MCP server included (#724), so the
    CLI and MCP no longer race on read-modify-writes or on the git index.
    The lock is re-entrant within a thread (a per-thread depth count keyed
    by the vault's realpath), because flock on a second fd of the same file
    would deadlock against ourselves. Threads of one process take turns on a
    per-key threading.Lock, taken before the lock file is opened and held
    until it is closed (#745): on NFS the flock belongs to the process, so it
    cannot keep two threads apart (see the NFS note below). Coroutines that share
    a thread share its depth count, so none may hold the lock across an
    await. With `timeout` (seconds) it raises
    VaultLockTimeout, carrying the holder note, instead of waiting forever.
    The holder ("host:pid") is written into the lock file for diagnostics.

    For one release it also takes the pre-#724 lock, .schist/cli-write.lock,
    after write.lock and released before it. Older CLIs take only that file,
    so the order cannot deadlock. Remove after the next release.

    NFS: Linux emulates flock on NFS with POSIX (fcntl) locks, which belong
    to the process, not to the open file description, and closing ANY fd on
    the file drops them. Invariant: never open or close write.lock while
    holding it. The fd that holds the lock is the only one this process
    keeps on the file, and read_holder (which opens it) runs only while
    waiting for the lock, never while holding it. A thread waiting on the
    in-process lock touches neither the file nor read_holder, since another
    thread of this process holds the lock.
    """
    import time

    key = os.path.realpath(vault_path)
    depth = getattr(_held, 'depth', None)
    if depth is None:
        depth = _held.depth = {}
    if depth.get(key, 0) > 0:
        depth[key] += 1
        try:
            yield
        finally:
            depth[key] -= 1
        return

    start = time.monotonic()
    thread_lock = _thread_lock(key)
    _wait_for_thread_lock(thread_lock, timeout, start)
    try:
        yield from _hold_vault_flock(vault_path, key, depth, timeout, start)
    finally:
        thread_lock.release()


def _hold_vault_flock(vault_path, key, depth, timeout, start):
    """vault_write_lock's flock half, run while holding the in-process lock."""
    import fcntl
    import socket

    os.makedirs(os.path.join(vault_path, '.schist'), exist_ok=True)
    fd, writable = _open_lock_file(_lock_path(vault_path))
    try:
        _wait_for_flock(fd, timeout, start, lambda: read_holder(vault_path),
                        _lock_path(vault_path))
        try:
            if writable:
                try:
                    os.ftruncate(fd, 0)
                    os.pwrite(fd, f'{socket.gethostname()}:{os.getpid()}\n'.encode(), 0)
                except OSError:
                    pass  # diagnostics only
            # Legacy lock (remove after the next release). Its holder can only
            # be an older CLI, which writes no note; and write.lock must not
            # be opened again here, since this process now holds it.
            legacy_path = _lock_path(vault_path, LEGACY_LOCK_FILENAME)
            legacy_fd, _ = _open_lock_file(legacy_path)
            try:
                _wait_for_flock(legacy_fd, timeout, start, lambda: _LEGACY_HOLDER, legacy_path)
                depth[key] = 1
                try:
                    yield
                finally:
                    depth.pop(key, None)
                    fcntl.flock(legacy_fd, fcntl.LOCK_UN)
            finally:
                os.close(legacy_fd)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


GLOBAL_SCOPE_FALLBACK_DIRS = [
    "notes", "papers", "concepts",
    "research", "decisions", "ops", "projects", "logs",
]

# Basename patterns of OS/editor litter (Finder metadata, Explorer thumbnails,
# editor backups). This exists because the #361 ignore guard hard-fails sync
# push on ANY .gitignore-excluded file under scope — but ignoring junk like
# `.DS_Store` is the most likely reason a hub admin ever edits the ignore
# file, and hard-failing on a Finder-created `research/.DS_Store` would brick
# EVERY sync on that spoke until the junk is hand-deleted (#388). Junk carries
# no vault content, so silently never syncing it loses nothing: files whose
# basename matches are warned about and skipped; any other ignored file under
# scope keeps the hard fail. Deliberately hardcoded, not user-configurable.
# Keep textually identical to IGNORE_GUARD_JUNK_BASENAMES in
# mcp-server/src/tools.ts (sync_status's blocked_by_ignored probe).
IGNORE_GUARD_JUNK_BASENAMES = ('.DS_Store', 'Thumbs.db', 'desktop.ini', '*~')

# Prefix of the success-with-warning message stage_scope_files returns when
# junk-allowlisted ignored files were skipped (#388). sync_push matches on
# this to surface the warning WITHOUT treating staging as failed — same
# contract as HOOK_STALL_WARNING_PREFIX below.
JUNK_SKIP_WARNING_PREFIX = "skipped .gitignore-excluded junk file(s)"

# Prefix of the success-with-warning line stage_scope_files returns when a
# `global` directory lies outside the spoke's sparse-checkout cone, so it is
# not staged (#734). sync_push prints it and keeps syncing.
SPARSE_SKIP_WARNING_PREFIX = "not staged: outside this spoke's sparse checkout"

# Every success-with-warning prefix stage_scope_files can return, one per line.
STAGE_WARNING_PREFIXES = (JUNK_SKIP_WARNING_PREFIX, SPARSE_SKIP_WARNING_PREFIX)


def _is_junk_basename(path: str) -> bool:
    """True when the path's basename matches the junk allowlist (#388).

    Ignored *directories* surface from the porcelain probe with a trailing
    slash; their basename is then '' which matches nothing — directories are
    never junk-skipped.

    A basename match alone is only a CANDIDATE: `research/secret-plan~`
    matches `*~` by name but may have been excluded by a content-targeting
    rule like `secret*` — exactly the #361 threat model. _confirmed_junk
    attributes the exclusion to its actual .gitignore pattern before
    anything is skipped.
    """
    base = path.rsplit('/', 1)[-1]
    return any(
        fnmatch.fnmatchcase(base, pattern)
        for pattern in IGNORE_GUARD_JUNK_BASENAMES
    )


def _is_junk_shaped_pattern(pattern: str) -> bool:
    """True when a .gitignore PATTERN is itself a junk-allowlist entry.

    Normalizes the anchoring prefix (`/` or `**/`) and any trailing `/`,
    then requires exact textual equality with an allowlist entry: `*~` and
    `**/.DS_Store` are junk-shaped; `secret*` and `research/.DS_Store` are
    not — anything an admin wrote to target content stays blocking.
    """
    if pattern.startswith('**/'):
        pattern = pattern[3:]
    elif pattern.startswith('/'):
        pattern = pattern[1:]
    return pattern.rstrip('/') in IGNORE_GUARD_JUNK_BASENAMES


def _confirmed_junk(vault_path: str, candidates: list[str]) -> set:
    """Subset of junk-basename candidates whose exclusion git attributes to
    a junk-shaped .gitignore pattern (#388 review).

    Classification must be by CAUSE, not name: `git check-ignore --verbose`
    names the pattern that excluded each path, and only allowlist-shaped
    patterns confirm a skip. `secret*` matching `secret-plan~` is a content
    rule silently eating a note — that file stays blocking.

    On probe failure (timeout, exit != 0, or a candidate git won't
    attribute), unconfirmed candidates stay BLOCKING — deliberately the
    OPPOSITE of the porcelain probe's availability-over-strictness stance.
    By this point we already KNOW ignored files exist; guessing "junk" on a
    broken probe is exactly the silent drop this guard exists to prevent.
    """
    if not candidates:
        return set()
    try:
        # -z: NUL-separated <source> <linenum> <pattern> <pathname> records —
        # nothing is C-quoted, so no un-escaping needed for odd filenames.
        # git only accepts -z together with --stdin, so candidates go on
        # stdin (NUL-terminated) rather than argv.
        # Bytes both ways (surrogateescape) so a name that is not valid UTF-8
        # reaches git unchanged instead of failing to encode (#692).
        result = subprocess.run(
            ['git', 'check-ignore', '--verbose', '--stdin', '-z'],
            cwd=vault_path, capture_output=True, timeout=30,
            input=('\0'.join(candidates) + '\0').encode('utf-8', 'surrogateescape'),
        )
    except subprocess.TimeoutExpired:
        return set()
    # check-ignore exits 0 when >=1 path is ignored (expected here: the
    # porcelain probe said ALL candidates are), 1 when none are, 128 on
    # error. Anything but 0 confirms nothing.
    if result.returncode != 0:
        return set()
    fields = result.stdout.decode('utf-8', 'surrogateescape').split('\0')
    confirmed = set()
    # The trailing NUL leaves a final '' element; walk whole 4-field records.
    for i in range(0, len(fields) - 3, 4):
        _source, _linenum, pattern, pathname = fields[i:i + 4]
        if _is_junk_shaped_pattern(pattern):
            confirmed.add(pathname)
    return confirmed & set(candidates)

# `git commit` runs the synchronous post-commit hook (schist-ingest), so it
# needs a generous ceiling — but it MUST have one. Without it a stalled ingest
# hangs `schist add`/`link`/`sync push` forever with no way out but kill
# (#256). Mirrors clone/pull/push, which all set one. Module-level so tests
# can shrink it instead of stalling a real hook for two minutes.
COMMIT_TIMEOUT = 120

# Prefix of the success-with-warning message commit() returns when the branch
# ref moved but the stalled post-commit hook had to be killed (#364). Callers
# match on this to surface the ingest-lag warning WITHOUT treating the commit
# as failed (truthful reporting, same contract as git-writer.ts commitWarning).
HOOK_STALL_WARNING_PREFIX = "committed, but the post-commit hook stalled"

# `git push` to a local/file remote runs receive-pack and its pre-receive
# hook chain as local children of the push. Same shape as COMMIT_TIMEOUT:
# generous (cold python3 + import schist in the hook), but present, and
# module-level so tests can shrink it.
PUSH_TIMEOUT = 60


def run_group_killable(
    cmd: list[str],
    cwd,
    timeout: float,
    env: dict | None = None,
) -> subprocess.CompletedProcess:
    """subprocess.run(capture_output=True, **_GIT_TEXT) whose timeout kills the
    child's WHOLE process group.

    Plain run(timeout=) SIGKILLs only the direct child. For multi-process git
    transports that leaves the rest of the tree alive and reparented to init —
    a timed-out `git push` orphans git-receive-pack blocked in waitpid on a
    pre-receive hook that has no reason to exit (#379; same mechanism the
    #364/#368 commit fix closed for the post-commit hook chain).

    On timeout: group-killed, reaped (bounded, in case a double-forked
    survivor outside the group holds a pipe open), then TimeoutExpired is
    re-raised so callers keep their existing handling. Unlike plain run(),
    the re-raised exception carries NO partial output (.output/.stderr are
    None) — callers migrating from run() must not read them.
    """
    proc = subprocess.Popen(
        cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        **_GIT_TEXT, start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            # start_new_session=True makes the child a session leader, so its
            # pid IS the process-group id.
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        raise subprocess.TimeoutExpired(cmd, timeout)
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def _head_sha(vault_path: str) -> str:
    """Best-effort HEAD sha; '' on failure, timeout, or an unborn branch."""
    try:
        result = subprocess.run(
            ['git', 'rev-parse', 'HEAD'],
            cwd=vault_path, capture_output=True, **_GIT_TEXT, timeout=30,
        )
    except subprocess.TimeoutExpired:
        return ''
    return result.stdout.strip() if result.returncode == 0 else ''


def _tree_entries(argv: list[str], vault_path: str, mode_sha_fields) -> dict | None:
    """Run a NUL-terminated ls-files/ls-tree listing → {path: (mode, sha)}.

    None on any failure, so callers cannot mistake a failed listing for an
    empty one. Paths are decoded with fsdecode to round-trip non-UTF-8 names
    exactly as `sync push` lists them (#694).
    """
    try:
        result = subprocess.run(argv, cwd=vault_path, capture_output=True, timeout=30)
    except subprocess.TimeoutExpired:
        return None
    if result.returncode != 0:
        return None
    entries = {}
    for rec in result.stdout.split(b"\0"):
        if not rec:
            continue
        meta, tab, path = rec.partition(b"\t")
        fields = meta.split()
        if not tab or len(fields) < 3:
            return None  # not the listing we asked for: unknown, never "landed"
        entries[os.fsdecode(path)] = mode_sha_fields(fields)
    return entries


def index_entries(vault_path: str, paths: list[str]) -> dict | None:
    """(mode, blob) of each path as currently STAGED; absent = not in the index."""
    return _tree_entries(
        ['git', '--literal-pathspecs', 'ls-files', '-s', '-z', '--'] + paths,
        vault_path, lambda f: (f[0].decode(), f[1].decode()),
    )


def landed_via_concurrent_commit(vault_path: str, head_before: str,
                                 staged: dict) -> bool:
    """Did another writer already commit exactly what we staged?

    Two writers share one git index: the CLI and the MCP server both take
    vault_write_lock (#724), yet a writer that bypasses it (a manual `git`
    in the vault) still ends in a plain `git commit`, which commits EVERYTHING staged. So a commit can
    sweep the other writer's staged paths, and the loser's own commit then
    fails with nothing left to commit, although its content is on the branch.

    Decided by repo state, never by git's (localized) message: HEAD must have
    moved since `head_before` (taken before staging), and every path must sit
    in HEAD with the exact (mode, blob) we staged — or be absent from HEAD if
    we staged its deletion (absent from `staged`). HEAD moving alone is not
    enough: a concurrent pull that autostashed our change also moves HEAD and
    leaves the index equal to HEAD, with our content in a stash, not a commit.
    """
    head_now = _head_sha(vault_path)
    if not head_now or head_now == head_before:
        return False
    paths = list(staged)
    in_head = _tree_entries(
        ['git', '--literal-pathspecs', 'ls-tree', '-z', 'HEAD', '--'] + paths,
        vault_path, lambda f: (f[0].decode(), f[2].decode()),
    )
    if in_head is None:
        return False
    # staged[p] is None for a staged deletion: then HEAD must not have it.
    return all(in_head.get(p) == staged[p] for p in paths)


def require_clean_write_path(vault_path: str, rel_path: str) -> None:
    """Refuse changes to a writer-owned path before touching disk or the index."""
    def inspect(args):
        try:
            return subprocess.run(
                ['git', '--no-optional-locks', '--literal-pathspecs', *args, '--', rel_path],
                cwd=vault_path, capture_output=True, **_GIT_TEXT, timeout=60,
                env={**os.environ, 'LC_ALL': 'C'},
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SystemExit(f'Error: could not check changes to {rel_path}: {exc}') from None

    status = inspect(['status', '--porcelain=v1', '--untracked-files=all', '--ignored=matching'])
    if (status.returncode and 'not a git repository' in status.stderr
            and not os.path.lexists(os.path.join(vault_path, '.git'))):
        # Standalone directories have no index. Preserve the file-only write
        # and the subsequent warning that Git could not commit it.
        return
    if status.returncode or status.stdout:
        detail = status.stderr.strip() or f'commit or set aside edits to {rel_path} before writing'
        raise SystemExit(f'Error: {detail}')
    # Status can omit worktree differences for either of these index flags.
    entries = inspect(['ls-files', '-v', '-z'])
    if entries.returncode:
        raise SystemExit(f'Error: could not inspect the index for {rel_path}: {entries.stderr.strip()}')
    if any(entry[0].islower() or entry[0] == 'S' for entry in entries.stdout.split('\0') if entry):
        raise SystemExit(f'Error: clear assume-unchanged or skip-worktree on {rel_path} before writing')



def commit(vault_path: str, message: str, files: list[str] | None = None,
           *, stage: bool = True) -> tuple[bool, str]:
    """Stage and commit in the vault repo.

    `stage=False` commits what is ALREADY staged and runs no `git add`. A caller
    that has staged and listed its own changes (sync push) must use it: a staged
    deletion is gone from both the index and the working tree, so re-adding it
    by name fails with "pathspec did not match" (#696). `files` is ignored then;
    do not emulate it with `files=[]`, which means `git add .`.
    """
    try:
        if stage:
            add_args = files if files else ['.']
            subprocess.run(
                # `--` end-of-options: a note path beginning with `-` (e.g. a
                # vault-root `-inbox.md` reached via `schist link --source=-inbox.md`)
                # would otherwise be parsed as a git
                # option — silently mis-staging or erroring, leaving the edge written
                # to disk but uncommitted. Mirrors stage_scope_files and both TS
                # `git add` call sites (#428).
                ['git', '--literal-pathspecs', 'add', '--'] + add_args,
                cwd=vault_path, check=True, capture_output=True, **_GIT_TEXT,
                timeout=60,
            )
        # HEAD before the commit: git updates the branch ref BEFORE running
        # the post-commit hook, so a hook stall fires the timeout on a commit
        # that already landed. Comparing HEAD afterwards separates "commit
        # failed" from "commit landed, hook stalled" — returning False for
        # the latter made callers report an error (or sync retry) for a
        # write that succeeded (#364; mirrors git-writer.ts #336/#355).
        pre_head = _head_sha(vault_path)
        # Group-killable so the timeout takes the whole hook chain (sh →
        # schist-ingest) with it — the orphaned hook kept running (it can
        # hold the SQLite write lock) and held the stdout/stderr pipes open,
        # so run()'s post-kill reap blocked for the hook's full runtime ON
        # TOP of the timeout (#364). Mirrors the TS side's detached:true +
        # process.kill(-pid) from #355. Pattern shared with push (#379) via
        # run_group_killable.
        try:
            result = run_group_killable(
                (['git', '--literal-pathspecs', 'commit', '--only', '-m', message, '--', *files]
                 if stage and files else ['git', 'commit', '-m', message]),
                cwd=vault_path, timeout=COMMIT_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            post_head = _head_sha(vault_path)
            if post_head and post_head != pre_head:
                return True, (
                    f"{HOOK_STALL_WARNING_PREFIX} past {COMMIT_TIMEOUT}s "
                    f"and was killed — the index may lag this write until "
                    f"the next ingest"
                )
            return False, (
                f"git commit timed out after {COMMIT_TIMEOUT}s "
                f"(post-commit ingest may be stalled)"
            )
        output = result.stdout + result.stderr
        return result.returncode == 0, output.strip()
    except subprocess.TimeoutExpired:
        # Only `git add` still reaches here (commit handles its own timeout
        # above); no hook runs on add — the usual culprits are an NFS stall
        # or a stale index.lock, same as stage_scope_files.
        return False, "git add timed out after 60s (NFS stall or stale index lock?)"
    except subprocess.CalledProcessError as e:
        return False, (e.stdout or '') + (e.stderr or '')


def run_git_for_path(argv: list[str], timeout: float = 5,
                     env: dict | None = None) -> subprocess.CompletedProcess:
    """Run a git command whose stdout is a filesystem path.

    Bytes, then `os.fsdecode`: the string goes into `Path()`, and a strict
    decode raised on a vault whose path is not valid UTF-8 while
    `errors="replace"` would have silently pointed at a different directory
    (#692). stderr is only displayed, so it takes the same decode. Shared by
    sync.py and doctor.py so the two cannot drift: doctor's `_hooks_dir` runs
    BEFORE sync's `rev-parse` and used to raise first.
    """
    raw = subprocess.run(argv, capture_output=True, timeout=timeout, env=env)
    return subprocess.CompletedProcess(
        argv, raw.returncode, os.fsdecode(raw.stdout), os.fsdecode(raw.stderr)
    )


def current_branch(vault_path: str) -> str:
    """Return current git branch name.

    Returns '' on timeout — callers already treat empty as detached HEAD
    and fall back conservatively (see has_unpushed_commits). #314.
    """
    try:
        result = subprocess.run(
            ['git', 'branch', '--show-current'],
            cwd=vault_path, capture_output=True, timeout=30,
        )
    except subprocess.TimeoutExpired:
        return ''
    # The name goes straight back into `git pull origin <branch>`, so it must
    # round-trip byte for byte: fsdecode (surrogateescape) keeps a branch that
    # is not valid UTF-8 intact, where a strict decode raised and `replace`
    # would have named a branch that does not exist (#692).
    return os.fsdecode(result.stdout).strip()


def clone_shallow(hub_url: str, dest: str, depth: int = 1) -> tuple[bool, str]:
    """Shallow clone from hub with no checkout (for sparse-checkout setup)."""
    try:
        result = subprocess.run(
            ['git', 'clone', f'--depth={depth}', '--no-checkout', hub_url, dest],
            capture_output=True, **_GIT_TEXT, timeout=120,
        )
        output = result.stdout + result.stderr
        return result.returncode == 0, output.strip()
    except subprocess.TimeoutExpired:
        return False, "Clone timed out after 120s"
    except subprocess.CalledProcessError as e:
        return False, (e.stdout or '') + (e.stderr or '')


def setup_sparse_checkout(vault_path: str, scope: str) -> tuple[bool, str]:
    """Enable sparse-checkout cone mode and set scope directories.

    Cone mode includes all root-level files automatically, so vault.yaml
    and other root configs are always available. `global` is a logical
    scope, not a directory: it expands to every content directory, or the
    cone would be a single nonexistent global/ and check out no notes (#786).
    Those directories come from the COMMITTED schist.yaml: the clone has no
    checkout yet, so the file is not on disk, and reading the disk would set
    the cone from the packaged list and leave out every directory the vault
    adds (#734).
    """
    if scope == "global":
        dirs = _global_scope_dirs(vault_path, _committed_schist_yaml(vault_path))
    else:
        dirs = scope_dirs(scope)
    try:
        # All three are local index/worktree operations, but each can hang
        # indefinitely on a stale index.lock or an NFS stall (#345) — the
        # spoke-init path then blocks forever with no error. Bound them like
        # every other git call in this module.
        subprocess.run(
            ['git', 'sparse-checkout', 'init', '--cone'],
            cwd=vault_path, check=True, capture_output=True, **_GIT_TEXT,
            timeout=30,
        )
        subprocess.run(
            ['git', 'sparse-checkout', 'set', *dirs],
            cwd=vault_path, check=True, capture_output=True, **_GIT_TEXT,
            timeout=30,
        )
        # This checkout materializes the entire scope worktree — bulk I/O, not
        # a lock-shaped op — so it gets the 120s clone/commit ceiling, not the
        # 30s config-op ceiling above. On a large vault over NFS/Lustre 30s is
        # a deterministic hard failure of the documented re-clone recovery.
        result = subprocess.run(
            ['git', 'checkout'],
            cwd=vault_path, capture_output=True, **_GIT_TEXT,
            timeout=120,
        )
        output = result.stdout + result.stderr
        return result.returncode == 0, output.strip()
    except subprocess.TimeoutExpired as e:
        cmd = ' '.join(e.cmd) if isinstance(e.cmd, list) else str(e.cmd)
        return False, f"{cmd} timed out after {e.timeout}s (stale index.lock or NFS stall?)"
    except subprocess.CalledProcessError as e:
        return False, (e.stdout or '') + (e.stderr or '')


# pull_rebase's own timeout banner. sync_pull matches it with startswith
# rather than re-deriving "was this a network problem?" from the string
# git_ops just built: a substring round-trip through _is_network_error broke
# the first cut of #567 (the honest rewording dropped the bare "timed out"
# token the matcher keyed on) and _is_network_error is loose enough to call a
# CONFLICT in a file named "...port-forwarding-timed-connection.md" a network
# error. Anchor on the producer's own token at line start (#535/#537).
PULL_NO_RESPONSE_PREFIX = "Pull timed out after 60s with no response from the hub"

# Distinguishes the two timeout returns below. Both open with
# PULL_NO_RESPONSE_PREFIX, but only one of them managed to abort the rebase.
# When the abort ALSO timed out the working tree may be mid-rebase with
# commits partly applied, so "no changes were pulled" is not established and
# callers must not print it (#571 review).
PULL_ABORT_FAILED_MARKER = "rebase --abort also timed out"

# push()'s own timeout banner. Named for the same reason as the pull prefix
# above: sync classifies it by matching the producer's token at line start
# rather than by finding a bare "timed out" substring anywhere in the output,
# which a vault FILE NAME can also satisfy (#584).
PUSH_NO_RESPONSE_PREFIX = "Push timed out after"

# pull_rebase's banner for an autostash pull (`sync pull --autostash`) that
# did not hand the user's uncommitted edits back. `git pull --autostash`
# reports that with exit 0 -- whether the stash conflicted with the incoming
# changes or could not be applied at all -- so without this the pull read as
# a clean success while the edits sat unannounced in the stash (or the tree
# held conflict markers the next `sync push` would stage). Producer-owned and
# line-anchored, like the prefixes above: the stash output itself says
# "conflicts", which every loose conflict matcher (CLI and MCP) would
# otherwise read as a REBASE conflict.
PULL_AUTOSTASH_CONFLICT_PREFIX = (
    "Pulled, but your uncommitted edits conflict with the incoming changes"
)


def _stash_ref(vault_path: str) -> tuple[bool, str | None]:
    """(probe_ok, refs/stash commit or None when there is no stash).

    A missing ref (exit 1, no output) is a real answer -- "no stash" -- and is
    distinct from a failed probe, which must never be mistaken for one: the
    autostash check compares this value before and after the pull.
    """
    try:
        result = subprocess.run(
            ['git', 'rev-parse', '-q', '--verify', 'refs/stash'],
            cwd=vault_path, capture_output=True, **_GIT_TEXT, timeout=10,
        )
    except subprocess.TimeoutExpired:
        return False, None
    if result.returncode == 0 and result.stdout.strip():
        return True, result.stdout.strip()
    if result.returncode == 1 and not result.stdout.strip():
        return True, None
    return False, None


def _git_names(vault_path: str, args: list[str]) -> set[str] | None:
    """NUL-separated path list from a git command, or None if it failed.

    Read as bytes and decoded with surrogateescape, like every other `-z`
    read here (#698), so a non-UTF-8 name compares exactly.
    """
    try:
        result = subprocess.run(
            ['git', *args, '-z'],
            cwd=vault_path, capture_output=True, timeout=10,
        )
    except subprocess.TimeoutExpired:
        return None
    if result.returncode != 0:
        return None
    text = result.stdout.decode('utf-8', 'surrogateescape')
    return {name for name in text.split('\0') if name}


def has_unmerged_entries(vault_path: str) -> bool | None:
    """True if the index has unmerged (conflicted) entries; None if unknown."""
    names = _git_names(vault_path, ['ls-files', '--unmerged'])
    return None if names is None else bool(names)


def _check_autostash(vault_path: str, stash_before: str | None,
                     output: str) -> tuple[bool, str] | None:
    """After an exit-0 autostash pull: were the user's edits handed back?

    On success git applies the autostash and never stores it, so refs/stash
    is unchanged. If refs/stash MOVED, the edits were not (fully) re-applied
    and git stored them -- whether the re-apply conflicted or failed outright
    (e.g. a hook or another writer changed a stashed path during the pull).
    That is always a failure, reported with the stash's SHA. Unmerged entries
    decide only whether the tree needs resetting so conflict markers cannot
    be pushed -- and the reset happens only if every path that now differs
    from HEAD is one the stash holds. Anything else changed the tree after
    git stopped, and is not ours to discard.

    Residual window: a writer that changes one of the stashed paths between
    that check and the reset still loses that change. Git offers no way to
    make the comparison and the reset atomic.

    Returns None when the edits were handed back.
    """
    probe_ok, stash_after = _stash_ref(vault_path)
    if not probe_ok:
        return False, (
            f"{PULL_AUTOSTASH_CONFLICT_PREFIX}, or may: whether they were "
            "re-applied could not be checked. Look at `git stash list` in the "
            "vault for an entry named \"autostash\" before the next sync.\n"
            + output
        )
    if stash_after == stash_before:
        return None
    sha = stash_after[:12]
    unmerged = has_unmerged_entries(vault_path)
    if unmerged is False:
        return False, (
            f"{PULL_AUTOSTASH_CONFLICT_PREFIX}: they were NOT re-applied and "
            f"are saved in the git stash ({sha}). The working tree was not "
            "changed. To restore them: `git stash pop` in the vault, resolve "
            "anything it reports, then sync again.\n" + output
        )
    if unmerged is None:
        return False, (
            f"{PULL_AUTOSTASH_CONFLICT_PREFIX}: they are saved in the git "
            f"stash ({sha}), but the tree's conflict state could not be read, "
            "so it was left as-is. Check `git status` for conflict markers "
            "before the next sync.\n" + output
        )
    stashed: set[str] | None = set()
    for spec in ([f'{stash_after}^1', stash_after],
                 [f'{stash_after}^1', f'{stash_after}^2']):
        names = _git_names(vault_path, ['diff', '--name-only', *spec])
        if names is None:
            stashed = None
            break
        stashed |= names
    dirty = _git_names(vault_path, ['diff', '--name-only', 'HEAD'])
    if stashed is None or dirty is None or not dirty <= stashed:
        extra = (sorted(dirty - stashed)
                 if stashed is not None and dirty is not None else [])
        detail = (f" Paths changed by something else: {', '.join(extra)}."
                  if extra else "")
        return False, (
            f"{PULL_AUTOSTASH_CONFLICT_PREFIX}: they are saved in the git "
            f"stash ({sha}). The tree holds conflict markers, but it also "
            "differs from what git left in ways the stash does not account "
            f"for, so it was NOT reset.{detail} Resolve the conflicts by hand "
            "(`git status`) before the next sync.\n" + output
        )
    try:
        reset = subprocess.run(
            ['git', 'reset', '-q', '--hard', 'HEAD'],
            cwd=vault_path, capture_output=True, **_GIT_TEXT, timeout=30,
        )
        reset_ok = reset.returncode == 0
    except subprocess.TimeoutExpired:
        reset_ok = False
    tree = ("The working tree was reset to the pulled commit."
            if reset_ok else
            "Resetting the working tree to the pulled commit FAILED, so it "
            "still holds conflict markers: run `git reset --hard HEAD` in the "
            "vault (your edits are in the stash) before the next sync.")
    return False, (
        f"{PULL_AUTOSTASH_CONFLICT_PREFIX}. They are saved in the git stash "
        f"({sha}); {tree} To restore them: `git stash pop` in the vault, "
        "resolve the conflicts, then sync again.\n" + output
    )


def _partial_output(exc: subprocess.TimeoutExpired) -> str:
    """Whatever a timed-out child had written before it was killed.

    `subprocess.run` attaches it to the exception and then the usual
    `except TimeoutExpired:` throws it away. In text mode these are str, but
    they are bytes when a caller runs binary — and either can be None — so
    normalize rather than assume (#567).
    """
    parts = []
    for stream in (exc.stdout, exc.stderr):
        if not stream:
            continue
        if isinstance(stream, bytes):
            stream = stream.decode('utf-8', 'replace')
        parts.append(stream.strip())
    return "\n".join(p for p in parts if p).strip()


_DETACHED_HEAD_MESSAGE = (
    "Could not determine current branch (detached HEAD, git failure, or timeout); "
    "if a previous sync --force left HEAD detached, reattach with "
    "'git checkout <branch>' in the vault"
)


def pull_rebase(vault_path: str, autostash: bool = False) -> tuple[bool, str]:
    """Pull with rebase from origin. Aborts rebase on conflict.

    `autostash` is opt-in and only for pulls a person or agent explicitly
    asked for (`schist sync pull --autostash`, MCP `sync_retry
    mode=pull-rebase-push`). Implicit pulls -- the MCP's pre-read pull, the
    push path's recovery, scheduled jobs -- keep refusing on a dirty tree:
    `--no-autostash` is passed explicitly so a user's `rebase.autoStash`
    config cannot turn one into a silent stash.

    This fetches and rebases in one network-bound step. `schist sync pull`
    instead runs fetch_origin outside the vault write lock and
    rebase_onto_fetched inside it (#724), so the hub's latency never holds
    the lock.
    """
    def command(branch: str) -> list[str]:
        return ['git', 'pull', '--rebase',
                '--autostash' if autostash else '--no-autostash', 'origin', branch]

    return _rebase_onto_origin(vault_path, autostash, command, _pull_timeout_message)


def _remote_tracking_ref(branch: str) -> str:
    """Full ref name, so a local branch called `origin/<branch>` cannot shadow it."""
    return f'refs/remotes/origin/{branch}'


def rebase_onto_fetched(vault_path: str, autostash: bool = False,
                        fetched_branch: "str | None" = None) -> tuple[bool, str]:
    """Rebase the current branch onto the already-fetched origin/<branch>.

    No network: the caller fetched first (fetch_origin). Same contract as
    pull_rebase -- detached-HEAD refusal, opt-in autostash with the same
    stash check, abort on conflict, the same (ok, output) shape -- so
    `schist sync pull` can hold the vault write lock for this step only.

    `fetched_branch` is the branch fetch_origin fetched. The fetch ran
    without the lock, so another writer may have checked out a different
    branch since; rebasing that one onto a remote-tracking ref this pull
    never refreshed would be wrong, so a mismatch refuses instead.
    """
    if fetched_branch is not None:
        branch_now = current_branch(vault_path)
        if branch_now and branch_now != fetched_branch:
            return False, (
                f"The vault switched from branch '{fetched_branch}' to '{branch_now}' "
                "while the pull was fetching, so nothing was rebased. Run "
                "`schist sync pull` again."
            )

    def command(branch: str) -> list[str]:
        return ['git', 'rebase',
                '--autostash' if autostash else '--no-autostash', _remote_tracking_ref(branch)]

    return _rebase_onto_origin(vault_path, autostash, command, _local_rebase_timeout_message)


def fetch_origin(vault_path: str, branch: str) -> tuple[bool, str]:
    """`git fetch origin <branch>`, returning (ok, output) for classification.

    The failure output is what pull_rebase's `git pull` would have printed for
    the same transport error, and a timeout carries PULL_NO_RESPONSE_PREFIX
    plus the child's partial output, so sync's pull-failure classification
    (unreachable, refused, ...) reads it unchanged.

    The refspec is explicit because a spoke is a shallow, hence
    single-branch, clone: its configured refspec covers only the hub's
    default branch, and a bare `git fetch origin <branch>` for any other
    branch updates FETCH_HEAD but not origin/<branch>, which
    rebase_onto_fetched reads. FETCH_HEAD is no substitute: a concurrent
    fetch overwrites it.
    """
    try:
        result = subprocess.run(
            ['git', 'fetch', 'origin', f'+refs/heads/{branch}:{_remote_tracking_ref(branch)}'],
            cwd=vault_path, capture_output=True, **_GIT_TEXT, timeout=60,
        )
    except subprocess.TimeoutExpired as timeout_exc:
        partial = _partial_output(timeout_exc)
        detail = f"\n{partial}" if partial else ""
        return False, (f"{PULL_NO_RESPONSE_PREFIX} "
                       "(hub unreachable, VPN down, or a stalled transport); "
                       "no changes were applied." + detail)
    except OSError as e:
        return False, f"git fetch could not run: {e}"
    output = (result.stdout + result.stderr).strip()
    return result.returncode == 0, output


def _pull_timeout_message(timeout_exc: subprocess.TimeoutExpired, abort_timed_out: bool) -> str:
    if abort_timed_out:
        return (f"{PULL_NO_RESPONSE_PREFIX} "
                "(rebase --abort also timed out; rerun sync to clean up)")
    # Keep whatever the child managed to emit before the cap fired (#567).
    # subprocess.run DISCARDS it on TimeoutExpired, so an unreachable hub
    # produced a bare "Pull timed out after 60s" carrying no evidence of
    # anything — and the caller then could not tell a dead network from a
    # stalled rebase. Worse, ssh's default connect timeout on macOS (~75s,
    # the TCP SYN retry budget) is LONGER than this 60s cap, so on a down
    # VPN ssh never reaches its own "Operation timed out" line: the wrapper
    # kills the only process that knows the answer. Naming "no response
    # from the hub" is therefore the honest phrasing AND the one
    # _is_network_error already classifies — since #584 via the
    # line-anchored PULL_NO_RESPONSE_PREFIX rather than the bare
    # "timed out" substring this comment used to name — which is what
    # puts this on the unreachable side of the sync-gating axis instead
    # of the refused side.
    partial = _partial_output(timeout_exc)
    detail = f"\n{partial}" if partial else ""
    return (f"{PULL_NO_RESPONSE_PREFIX} "
            "(hub unreachable, VPN down, or a stalled transport); "
            "no changes were applied." + detail)


def _local_rebase_timeout_message(timeout_exc: subprocess.TimeoutExpired,
                                  abort_timed_out: bool) -> str:
    # A local rebase has no hub to blame: name the stall instead, and never
    # open with PULL_NO_RESPONSE_PREFIX, which classifies as unreachable.
    if abort_timed_out:
        return (f"Rebase onto the fetched hub branch timed out after {timeout_exc.timeout}s "
                f"(stale index.lock or NFS stall?), and {PULL_ABORT_FAILED_MARKER}; "
                "rerun sync to clean up")
    return (f"Rebase onto the fetched hub branch timed out after {timeout_exc.timeout}s "
            "(stale index.lock or NFS stall?); the rebase was aborted")


def _rebase_onto_origin(vault_path, autostash, command, timeout_message) -> tuple[bool, str]:
    """Shared body of pull_rebase and rebase_onto_fetched."""
    try:
        branch = current_branch(vault_path)
        if not branch:
            # '' would be passed straight through as the refspec, and
            # `git pull --rebase origin ''` SUCCEEDS — it fetches the
            # remote's default-branch HEAD and silently rebases the current
            # branch onto it (verified on git 2.50). Fail loudly instead. #325
            return False, _DETACHED_HEAD_MESSAGE
        # With --autostash, an uncommitted edit to a tracked file no longer
        # fails the pull ("cannot pull with rebase: You have unstaged
        # changes"): git stashes the edits, rebases, and re-applies them. A
        # rebase conflict's `rebase --abort` below re-applies the stash too.
        stash_before = None
        if autostash:
            probe_ok, stash_before = _stash_ref(vault_path)
            if not probe_ok:
                return False, (
                    "Could not read the git stash state, so an autostash pull "
                    "could not verify it would hand your edits back; nothing "
                    "was pulled. Check `git stash list` in the vault, or "
                    "commit the edits and pull without --autostash."
                )
        result = subprocess.run(
            command(branch),
            cwd=vault_path, capture_output=True, **_GIT_TEXT, timeout=60,
        )
        output = result.stdout + result.stderr
        if result.returncode == 0 and autostash:
            stash_result = _check_autostash(
                vault_path, stash_before, output.strip())
            if stash_result is not None:
                return stash_result
        if result.returncode != 0:
            # Abort the failed rebase to restore clean state. Best-effort and
            # bounded (#321): if the abort itself stalls (NFS, stale lock),
            # surface the original pull error — sync's cleanup_stale_git_state
            # clears leftover rebase state on the next run.
            try:
                subprocess.run(
                    ['git', 'rebase', '--abort'],
                    cwd=vault_path, capture_output=True, **_GIT_TEXT, timeout=30,
                )
            except subprocess.TimeoutExpired:
                output += "\n(rebase --abort also timed out after 30s; rerun sync to clean up)"
            return False, output.strip()
        return True, output.strip()
    except subprocess.TimeoutExpired as timeout_exc:
        # Abort any in-progress rebase to restore clean state (bounded, #321).
        try:
            subprocess.run(
                ['git', 'rebase', '--abort'],
                cwd=vault_path, capture_output=True, **_GIT_TEXT, timeout=30,
            )
        except subprocess.TimeoutExpired:
            return False, timeout_message(timeout_exc, True)
        return False, timeout_message(timeout_exc, False)
    except subprocess.CalledProcessError as e:
        return False, (e.stdout or '') + (e.stderr or '')


def push(vault_path: str) -> tuple[bool, str]:
    """Push current branch to origin."""
    try:
        branch = current_branch(vault_path)
        if not branch:
            # `git push origin ''` fails with the cryptic "fatal: invalid
            # refspec ''" (git 2.50); older gits may treat it as a no-op
            # while sync_push reports success. Name the real cause. #325
            return False, (
                "Could not determine current branch (detached HEAD, git failure, or timeout); "
                "if a previous sync --force left HEAD detached, reattach with "
                "'git checkout <branch>' in the vault"
            )
        # Group-killable (#379): on a local/file remote the push runs
        # git-receive-pack and the pre-receive hook chain as local children;
        # plain run(timeout=) killed only the push client and left
        # receive-pack blocked in waitpid on a hook with no reason to exit.
        result = run_group_killable(
            ['git', 'push', 'origin', branch],
            cwd=vault_path, timeout=PUSH_TIMEOUT,
        )
        output = result.stdout + result.stderr
        return result.returncode == 0, output.strip()
    except subprocess.TimeoutExpired:
        return False, f"{PUSH_NO_RESPONSE_PREFIX} {PUSH_TIMEOUT}s"
    except subprocess.CalledProcessError as e:
        return False, (e.stdout or '') + (e.stderr or '')


def has_uncommitted_changes(vault_path: str) -> bool:
    """Check for staged or unstaged changes.

    Returns True on timeout (conservative: the sync path then attempts the
    stage/commit — whose own timeouts surface a real error message — rather
    than silently skipping a push). #314.

    --no-optional-locks: plain `git status` may take index.lock to write back
    a refreshed index, and a concurrent MCP commit then fails on the lock
    (#719, #724). The refresh is only a cache; the answer is the same.
    """
    try:
        result = subprocess.run(
            ['git', '--no-optional-locks', 'status', '--porcelain'],
            cwd=vault_path, capture_output=True, **_GIT_TEXT, timeout=30,
        )
    except subprocess.TimeoutExpired:
        return True
    if result.returncode != 0:
        # A failed `git status` prints nothing to stdout, so the old
        # `bool(result.stdout.strip())` read a corrupt .git, a held index
        # lock, or a missing git binary as "no changes" — and sync_push then
        # skipped the stage/commit branch and exited 0 having pushed nothing
        # (#467). Answer conservatively, exactly as has_unpushed_commits
        # below already does: claim there IS work, so the real failure
        # surfaces from the stage/commit path with git's own message.
        return True
    return bool(result.stdout.strip())


def uncommitted_markdown(vault_path: str) -> list[str]:
    """Paths of markdown files with staged, unstaged or untracked changes.

    The index is ingested from the working tree when a commit's post-commit
    hook runs. These paths may have changed since that read (#720). The
    caller narrows them to the files ingest would index. [] when
    the vault is not a git checkout or git fails: a staleness hint must not
    turn into an error. --no-optional-locks keeps this read from taking
    index.lock (see has_uncommitted_changes).
    """
    if not _is_repo_root(vault_path):
        return []
    try:
        result = subprocess.run(
            ['git', '--no-optional-locks', 'status', '--porcelain', '-z',
             '--untracked-files=all', '--', '*.md', 'schist.yaml'],
            cwd=vault_path, capture_output=True, timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError):
        return []
    if result.returncode != 0:
        return []
    paths = []
    fields = result.stdout.split(b'\0')
    i = 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        if len(entry) < 4:
            continue
        # A rename or copy entry is followed by its source path as a field of
        # its own; the destination is the one that matters.
        if entry[0:1] in (b'R', b'C') or entry[1:2] in (b'R', b'C'):
            if i < len(fields):
                paths.append(os.fsdecode(fields[i]))
                i += 1
        paths.append(os.fsdecode(entry[3:]))
    return paths


def _is_repo_root(vault_path: str) -> bool:
    """The vault is the top of its own git checkout. A vault that is only a
    subdirectory of another repository must not read that repository's HEAD
    or status as its own."""
    try:
        result = subprocess.run(
            ['git', 'rev-parse', '--show-toplevel'],
            cwd=vault_path, capture_output=True, **_GIT_TEXT, timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return (result.returncode == 0
            and os.path.realpath(result.stdout.strip()) == os.path.realpath(vault_path))


def vault_head(vault_path: str) -> str:
    """HEAD sha of a vault that is its own git checkout; '' for a non-git
    vault, a subdirectory of another repo, an unborn branch or a git failure."""
    return _head_sha(vault_path) if _is_repo_root(vault_path) else ''


def has_unpushed_commits(vault_path: str) -> bool:
    """Check if local branch is ahead of origin.

    Returns True if there are unpushed commits, or if the check fails
    (erring on the side of attempting a push).
    """
    branch = current_branch(vault_path)
    if not branch:
        return True  # Detached HEAD — let push attempt and report the real error
    try:
        result = subprocess.run(
            ['git', 'rev-list', f'origin/{branch}..HEAD', '--count'],
            cwd=vault_path, capture_output=True, **_GIT_TEXT, timeout=30,
        )
    except subprocess.TimeoutExpired:
        return True  # Can't determine (#314) — assume yes so push is attempted
    if result.returncode != 0:
        return True  # Can't determine — assume yes so push is attempted
    try:
        return int(result.stdout.strip()) > 0
    except ValueError:
        return True


def _display_path(path: str) -> str:
    """A path made safe to put in a one-line error or warning.

    `status --porcelain -z` hands names over unquoted, which also drops the
    escaping git's quoting used to give: a newline would split the message and
    an ESC would reach the terminal and the last-sync-error text agents read.
    Control characters, and the surrogates standing for bytes that are not
    UTF-8, are shown as \\xNN; U+2028 and U+2029 as \\uXXXX.
    """
    out = []
    for c in path:
        o = ord(c)
        if 0xDC80 <= o <= 0xDCFF:
            out.append("\\x%02x" % (o - 0xDC00))
        elif o < 0x20 or o == 0x7F or 0x80 <= o <= 0x9F:
            out.append("\\x%02x" % o)
        elif o in (0x2028, 0x2029):
            # Line breaks for JavaScript's `^` under `m`, which the MCP
            # server's failure classifiers read this text with (#813).
            out.append("\\u%04x" % o)
        else:
            out.append(c)
    return "".join(out)


def stage_scope_files(vault_path: str, scope: str) -> tuple[bool, str]:
    """Stage all files within the scope directory.

    Only stages files under the scope path. Root-level files (vault.yaml,
    schist.yaml) are NOT staged — spokes should not modify those.
    """
    # `git add` on an unmerged path marks it resolved WITH its conflict
    # markers, and the push would then publish them. Refuse instead; the tree
    # can be left this way by a stash that would not re-apply.
    if has_unmerged_entries(vault_path):
        return False, (
            "the working tree has unmerged (conflicted) files; resolve them "
            "(`git status`) before syncing, so conflict markers are not pushed"
        )
    try:
        warnings: list[str] = []
        if scope == "global":
            targets, outside_cone = _global_scope_split(vault_path)
            if outside_cone:
                shown = ' '.join(outside_cone)
                warnings.append(
                    f"{SPARSE_SKIP_WARNING_PREFIX}: {', '.join(d + '/' for d in outside_cone)} "
                    f"(listed in the vault's schist.yaml). Run "
                    f"`git sparse-checkout add {shown}` in the vault to check "
                    f"them out and sync them."
                )
        else:
            targets = _scope_targets(vault_path, scope)
        if not targets:
            return True, "\n".join(warnings)

        # timeout matches commit()'s git add (#256/#314): staging is the same
        # index-write operation and stalls the same way on NFS lock contention.
        result = subprocess.run(
            ['git', 'add', '--'] + targets,
            cwd=vault_path, capture_output=True, **_GIT_TEXT, timeout=60,
        )
        output = result.stdout + result.stderr
        if result.returncode != 0:
            return False, output.strip()

        # Directory pathspecs honor .gitignore with exit 0 and no output
        # (unlike explicit-file pathspecs, which git refuses loudly), so a
        # hub-committed .gitignore matching scope content makes `git add`
        # above silently skip those notes — they'd never reach the hub
        # (#361). Fail loudly instead: the error lands in stderr, which the
        # background-push sentinel records and sync_status surfaces.
        # Exception (#388): junk-allowlisted files only warn — see
        # IGNORE_GUARD_JUNK_BASENAMES.
        blocking, junk = ignored_scope_files(vault_path, scope)
        if blocking:
            shown = ', '.join(_display_path(p) for p in blocking[:10])
            if len(blocking) > 10:
                shown += f", … and {len(blocking) - 10} more"
            return False, (
                f"{len(blocking)} file(s) under scope '{scope}' are excluded "
                f"by .gitignore and would silently never reach the hub: "
                f"{shown}. Fix the vault .gitignore (hub-owned; see vault "
                f"root) or move the files out of the scope."
            )
        if junk:
            shown = ', '.join(_display_path(p) for p in junk[:10])
            if len(junk) > 10:
                shown += f", … and {len(junk) - 10} more"
            warnings.insert(0,
                f"{JUNK_SKIP_WARNING_PREFIX} under scope '{scope}' "
                f"(OS/editor litter, never syncs to the hub): {shown}. "
                f"Delete the file(s) to silence this warning."
            )
        if warnings:
            return True, "\n".join(warnings)
        return True, output.strip()
    except subprocess.TimeoutExpired:
        return False, 'git add timed out after 60s (NFS stall or stale index lock?)'
    except subprocess.CalledProcessError as e:
        return False, (e.stdout or '') + (e.stderr or '')


def scope_dirs(scope: str, vault_path: str | None = None) -> list[str]:
    """The directories a scope names: the content directories for `global`,
    else the scope path itself. No trailing slash. Pass `vault_path` so
    `global` reads the vault's own `schist.yaml` (#734)."""
    if scope == "global":
        return _global_scope_dirs(vault_path)
    return [scope.rstrip('/')]


def _scope_targets(vault_path: str, scope: str) -> list[str]:
    """Pathspecs a scope stages — shared by staging and the ignore guard so
    the two can't drift apart."""
    if scope == "global":
        return _global_scope_targets(vault_path)
    return [scope.rstrip('/') + '/']


def paths_outside_scope(vault_path: str, scope: str, paths: list[str]) -> list[str]:
    """The `paths` that do not live under the scope's directories.

    sync push commits whatever is staged, with no second `git add`. That
    re-add used to be an accidental tripwire: a stray staged path outside the
    sparse cone (or a staged deletion of a root file such as vault.yaml) made it
    fail, so nothing was committed and the stray stayed staged where it could be
    unstaged. Without it the stray lands in a LOCAL commit the hub then rejects
    on every later push (#696), so refuse before committing instead.

    Uses the configured directories, not `_scope_targets`: that drops a global
    dir that is empty on disk and untracked, which would misreport a staged
    deletion of its last file as out of scope.
    """
    dirs = [d + '/' for d in scope_dirs(scope, vault_path)]
    return [p for p in paths if not any(p.startswith(d) for d in dirs)]


def _ignored_paths_from_porcelain_z(raw: bytes) -> list[str]:
    """The `!! <path>` entries of `git status --porcelain -z` output.

    Entries are NUL-terminated `XY <path>`; a rename or copy (`R`/`C` in either
    column) is followed by one more NUL-terminated token, the original path,
    which must be skipped or it would be read as an entry of its own. Paths are
    decoded as UTF-8 with surrogateescape so undecodable bytes survive (they
    are re-encoded the same way for `check-ignore`).
    """
    tokens = raw.split(b'\0')
    ignored: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if len(tok) < 4:
            continue
        if tok[:3] == b'!! ':
            ignored.append(tok[3:].decode('utf-8', 'surrogateescape'))
        elif tok[0:1] in (b'R', b'C') or tok[1:2] in (b'R', b'C'):
            i += 1  # the rename/copy's original path
    return ignored


def ignored_scope_files(vault_path: str, scope: str) -> tuple[list[str], list[str]]:
    """On-disk files under the scope that .gitignore rules exclude (#361),
    partitioned into ``(blocking, junk)``.

    ``blocking`` are files a spoke wrote in good faith that `git add` skips
    with exit 0 — and that `git status --porcelain` omits, so an
    ignored-only change also never triggers the sync auto-commit. Callers
    treat a non-empty ``blocking`` list as a hard staging error.

    ``junk`` are files that BOTH match IGNORE_GUARD_JUNK_BASENAMES by
    basename AND were excluded by a junk-shaped .gitignore pattern
    (_confirmed_junk, #388) — OS/editor litter that carries no vault
    content. Callers warn about them and proceed; hard-failing on a
    Finder-created .DS_Store would brick every sync on the spoke. A file
    that merely LOOKS junky but was excluded by a content rule (`secret*`
    eating `secret-plan~`) stays blocking.

    Porcelain-probe failures (timeout, git error) return ([], []) —
    availability over strictness: the guard is a data-loss tripwire, not a
    gate the sync path should die behind when git itself is stalling.
    (_confirmed_junk takes the opposite stance on ITS probe; see there.)
    """
    targets = _scope_targets(vault_path, scope)
    if not targets:
        return [], []
    try:
        # -z: porcelain v1 double-quotes a name containing a space, newline or
        # `"` even with core.quotePath=off, and `line[3:]` then kept the quotes,
        # so `_is_junk_basename` no longer saw `*~` and an editor backup was
        # reported as a blocking ignored note (#698). With -z nothing is quoted.
        # Bytes, so a name that is not valid UTF-8 round-trips (#692).
        result = subprocess.run(
            ['git', 'status', '--porcelain', '-z', '--ignored=matching', '--'] + targets,
            cwd=vault_path, capture_output=True, timeout=30,
        )
    except subprocess.TimeoutExpired:
        return [], []
    if result.returncode != 0:
        return [], []
    ignored = _ignored_paths_from_porcelain_z(result.stdout)
    # Two-step junk classification: basename shape is only a candidate
    # filter; the exclusion must also be ATTRIBUTED to a junk-shaped
    # .gitignore pattern. Common path (no junk-looking files) never pays
    # for the extra check-ignore call.
    candidates = [f for f in ignored if _is_junk_basename(f)]
    confirmed = _confirmed_junk(vault_path, candidates)
    blocking = [f for f in ignored if f not in confirmed]
    junk = [f for f in ignored if f in confirmed]
    return blocking, junk


# Characters that make a pathspec a glob or give it magic (`:/` is the whole
# tree, `:!x` an exclusion). A `directories` entry containing one is dropped
# rather than staged, so a vault's schist.yaml cannot widen what a `global`
# push stages beyond plain top-level directories (#734).
_PATHSPEC_SPECIAL_CHARS = frozenset(':*?[\\')


def scope_dirs_from_config(raw: object) -> list[str] | None:
    """The `global` scope directories a parsed schist.yaml names, or None when
    it is not a mapping with a `directories` list.

    Each entry counts by its first path segment, as in ingest's
    `_configured_content_roots`: a nested `research/ai` makes `research/`
    content, so `global` stages all of `research/`, which is what the index
    reads. A segment that is not a plain directory name is dropped: absolute
    (`/etc`), `..`, dot-prefixed (`.schist`, `.git`), or containing a pathspec
    special character (`:`, `*`, `?`, `[`, backslash). Duplicates are merged,
    first occurrence first. Pinned against the MCP server's twin by
    schema/global-scope-dirs-parity.json.
    """
    dirs = raw.get("directories") if isinstance(raw, dict) else None
    if not isinstance(dirs, list):
        return None
    kept: list[str] = []
    for entry in dirs:
        parts = PurePosixPath(str(entry).rstrip("/")).parts
        if not parts:
            continue
        top = parts[0]
        if (top.startswith("/") or top == ".." or top.startswith(".")
                or any(c in _PATHSPEC_SPECIAL_CHARS for c in top)):
            continue
        if top not in kept:
            kept.append(top)
    return kept


def _vault_scope_dirs(vault_path: str, config_text: str | None = None) -> list[str] | None:
    """`scope_dirs_from_config` for the vault's schist.yaml, or None when the
    file is absent, unreadable or unparseable.

    `config_text` is the file's content when it is not on disk yet: a spoke is
    cloned with `--no-checkout`, so setup_sparse_checkout reads the committed
    copy instead.
    """
    try:
        import yaml  # lazily: `schist lock hold` imports this module on every MCP write
        if config_text is None:
            config_text = (Path(vault_path) / "schist.yaml").read_text(encoding="utf-8")
        raw = yaml.safe_load(config_text)
    except FileNotFoundError:
        return None
    except Exception:
        # Ingest refuses a corrupt schist.yaml outright; here the packaged list
        # is the safer failure, since a push that stages the defaults still
        # syncs every standard directory.
        return None
    return scope_dirs_from_config(raw)


def _committed_schist_yaml(vault_path: str) -> str | None:
    """HEAD's schist.yaml, or None when HEAD has none (or git fails)."""
    try:
        result = subprocess.run(
            ['git', 'show', 'HEAD:schist.yaml'],
            cwd=vault_path, capture_output=True, timeout=30,
        )
    except subprocess.TimeoutExpired:
        return None
    if result.returncode != 0:
        return None
    return result.stdout.decode('utf-8', 'replace')


def _global_scope_dirs(vault_path: str | None = None,
                       config_text: str | None = None) -> list[str]:
    """Return the content directories for logical `global` scope.

    With `vault_path`, a `directories` list in the vault's schist.yaml decides
    (#734): a directory the vault adds, such as `tools/`, was otherwise never
    staged, and `sync push` reported "Nothing to push" for edits in it. The
    packaged default.yaml is the fallback, and a vault list that is empty
    (or empty once unusable entries are dropped) also falls back, for the
    reason given below. `config_text` stands in for the file on disk; see
    `_vault_scope_dirs`.
    """
    if vault_path is not None:
        configured = _vault_scope_dirs(vault_path, config_text)
        if configured:
            return configured
    default_yaml = Path(__file__).resolve().parent / "default.yaml"
    resolved: list[str] = []
    try:
        import yaml  # lazily: `schist lock hold` imports this module on every MCP write
        raw = yaml.safe_load(default_yaml.read_text(encoding="utf-8"))
        dirs = raw.get("directories") if isinstance(raw, dict) else None
        if isinstance(dirs, dict):
            resolved = [str(v).rstrip("/") for v in dirs.values()]
        elif isinstance(dirs, list):
            resolved = [str(v).rstrip("/") for v in dirs]
    except Exception:
        pass
    # An empty result is "could not read the canonical list" — the very case
    # GLOBAL_SCOPE_FALLBACK_DIRS exists for — but it used to be RETURNED
    # instead of reaching it: `directories: {}` is a dict, so the old dict
    # branch returned [] and the fallback below was unreachable. Only a
    # missing or unparseable file ever got the fallback (#588).
    #
    # Empty is the dangerous value here, not a harmless one. _scope_targets
    # feeds both `git add` staging AND the #361 ignore guard, so an empty
    # list makes a `global` push stage nothing and the guard inspect
    # nothing — no error, and identical in every signal to a vault that
    # genuinely has no content yet. Same class as #583/#581.
    #
    # Entries that rstrip to empty are dropped for a smaller reason: a
    # `"/"` value became the pathspec "/", which git rejects outright
    # ("'/' is outside repository"), failing the whole staging run with a
    # message that names neither the config nor the install.
    return [d for d in resolved if d] or GLOBAL_SCOPE_FALLBACK_DIRS


def _sparse_cone_dirs(vault_path: str) -> set[str] | None:
    """The directories a cone-mode sparse checkout includes, or None when the
    checkout is not sparse, not in cone mode, or git cannot say (staging is
    then not filtered, and a failure stays loud)."""
    try:
        sparse = subprocess.run(
            ['git', 'config', '--bool', 'core.sparseCheckout'],
            cwd=vault_path, capture_output=True, **_GIT_TEXT, timeout=30,
        )
        if sparse.stdout.strip() != 'true':
            return None
        cone = subprocess.run(
            ['git', 'config', '--bool', 'core.sparseCheckoutCone'],
            cwd=vault_path, capture_output=True, **_GIT_TEXT, timeout=30,
        )
        if cone.stdout.strip() != 'true':
            return None
        listed = subprocess.run(
            ['git', 'sparse-checkout', 'list'],
            cwd=vault_path, capture_output=True, **_GIT_TEXT, timeout=30,
        )
    except subprocess.TimeoutExpired:
        return None
    if listed.returncode != 0:
        return None
    return {line.strip().rstrip('/') for line in listed.stdout.splitlines() if line.strip()}


def _global_scope_split(vault_path: str) -> tuple[list[str], list[str]]:
    """`(targets, outside_cone)` for logical `global` scope.

    `targets` are the configured directories that exist on disk or hold
    tracked files. On a cone-mode sparse spoke, a directory outside the cone
    goes to `outside_cone` instead: `git add` exits 1 on a pathspec that
    matches tracked paths outside the sparse definition, which failed every
    push on a spoke whose cone predates a directory the vault's schist.yaml
    added (#734). `git add --sparse` is not the answer: it would stage
    the deletion of every file the cone does not check out.
    """
    cone = _sparse_cone_dirs(vault_path)
    targets: list[str] = []
    outside: list[str] = []
    for d in _global_scope_dirs(vault_path):
        target = f"{d}/"
        if not (Path(vault_path) / d).exists():
            try:
                tracked = subprocess.run(
                    ['git', 'ls-files', '--', target],
                    cwd=vault_path, capture_output=True, **_GIT_TEXT, timeout=30,
                )
            except subprocess.TimeoutExpired:
                # Skip the stalled directory (#314): a partial target list stages
                # less than everything, which the next push attempt picks up —
                # better than hanging the whole sync path.
                continue
            if not (tracked.returncode == 0 and tracked.stdout.strip()):
                continue
        if cone is not None and d not in cone:
            outside.append(d)
        else:
            targets.append(target)
    return targets, outside


def _global_scope_targets(vault_path: str) -> list[str]:
    return _global_scope_split(vault_path)[0]
