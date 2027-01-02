# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""schist doctor — health check for schist setup."""

from __future__ import annotations

import itertools
import json
import os
import pwd
import re
import shlex
import shutil
import sqlite3
import stat as _stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import yaml

from . import git_ops
from .index_contract import INDEX_SCHEMA_VERSION
from .spoke_config import is_spoke, load_spoke_config
from .stale_temps import find_stale_temps

MIN_PYTHON = (3, 12)
MIN_NODE = (22, 0, 0)
_NODE_FIX = f"Install Node.js {MIN_NODE[0]}+ from nodejs.org or via nvm."
# mcp-server/package.json `devEngines` refuses every npm command below this
# version, and Node 22 bundles npm 10, so rebuild advice has to say so.
MIN_NPM = (11, 11)
_NPM_BUILD_NOTE = (
    f"(The build needs npm >= {MIN_NPM[0]}.{MIN_NPM[1]}; if `npm -v` is older, "
    "run `npm install -g npm@latest` first.) "
)
MIN_GIT = (2, 30)


@dataclass
class CheckResult:
    status: str  # PASS, FAIL, WARN, SKIP
    label: str
    message: str
    fix: Optional[str] = None


def _parse_semver(s: str) -> tuple[int, ...]:
    parts = s.lstrip("v").split(".")
    return tuple(int(p) for p in parts if p.isdigit())


def check_python() -> CheckResult:
    ver = sys.version_info[:3]
    ok = ver >= MIN_PYTHON
    return CheckResult(
        status="PASS" if ok else "FAIL",
        label="Python",
        message=f"{ver[0]}.{ver[1]}.{ver[2]}",
        fix=None if ok else "Install Python 3.12+ from python.org or your package manager.",
    )


def check_node() -> CheckResult:
    node = shutil.which("node")
    if not node:
        return CheckResult("FAIL", "Node.js", "not found",
                           _NODE_FIX)
    try:
        raw = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=5)
        ver_str = raw.stdout.strip()
        ver = _parse_semver(ver_str)
        ok = ver >= MIN_NODE
        return CheckResult(
            status="PASS" if ok else "FAIL",
            label="Node.js",
            message=ver_str,
            fix=None if ok else _NODE_FIX,
        )
    except Exception as e:
        return CheckResult("FAIL", "Node.js", f"error: {e}",
                           _NODE_FIX)


def check_node_for_host(vault_path: Optional[str],
                        hub_path: Optional[str]) -> CheckResult:
    """check_node, unless this is a hub-only host.

    The Node floor exists because the MCP server needs it (better-sqlite3
    requires >=22). A hub runs only git, the pre-receive hook, and
    schist-shell — all Python — so holding a hub-only host to the floor FAILs
    doctor for a runtime it never uses. "Hub-only" is deliberately narrow:
    --hub-path given, no vault, AND no schist MCP entry in any client config.
    A host that is also a spoke (vault given) or has the server registered
    still runs Node and is still checked.

    The SKIP fails closed: a --hub-path that is not a bare repo, or any MCP
    config that exists but cannot be read cleanly, means "can't tell", and
    can't-tell runs check_node.
    """
    if not hub_path or vault_path or not (Path(hub_path) / "objects").is_dir():
        return check_node()
    no_server, checked = _no_schist_mcp_server_registered()
    if not no_server:
        return check_node()
    where = ", ".join(checked) if checked else "none present"
    return CheckResult(
        "SKIP", "Node.js",
        "hub-only host (no vault, no schist MCP entry) does not run the MCP "
        f"server; MCP configs checked: {where}",
    )


def _no_schist_mcp_server_registered() -> tuple[bool, list[str]]:
    """(True, checked) only when every MCP config present parsed cleanly and
    none registers schist. Used to decide the hub-only Node SKIP, so anything
    unreadable or unrecognised answers False (fail closed).

    Beyond _discover_mcp_schist_entries, also looks at Claude Code's
    project-scope `projects.<path>.mcpServers` in ~/.claude.json and at a
    Codex `~/.codex/config.toml` that mentions schist. Those stay out of the
    shared parser because its other callers read `cfg["env"]` from what it
    returns; here only presence matters.
    """
    checked: list[str] = []
    try:
        for c in _mcp_config_candidates(None):
            if not c.exists():
                continue
            checked.append(str(c))
            data = json.loads(c.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return False, checked
            projects = data.get("projects")
            if isinstance(projects, dict):
                for proj in projects.values():
                    servers = proj.get("mcpServers") if isinstance(proj, dict) else None
                    if isinstance(servers, dict) and any(
                            name == "schist"
                            or (isinstance(cfg, dict) and _looks_like_schist_entry(cfg))
                            for name, cfg in servers.items()):
                        return False, checked
        codex = Path.home() / ".codex" / "config.toml"
        if codex.exists():
            checked.append(str(codex))
            if "schist" in codex.read_text(encoding="utf-8"):
                return False, checked
    except Exception:
        return False, checked
    if _discover_mcp_schist_entries(None, include_malformed=True):
        return False, checked
    return True, checked


def check_uv() -> CheckResult:
    """Check for `uv` — schist's recommended Python package manager.

    Reports PASS when uv is available with version info, WARN when missing
    (pip still works as a fallback for the documented install paths). Not
    a FAIL because end-users installing the published `schist` wheel from
    PyPI never need uv; the recommendation is for source/development use.
    """
    uv = shutil.which("uv")
    if not uv:
        return CheckResult(
            "WARN", "uv", "not found",
            "Recommended: install uv from https://docs.astral.sh/uv/getting-started/installation/ "
            "(pip continues to work as a fallback).",
        )
    try:
        raw = subprocess.run([uv, "--version"], capture_output=True, text=True, timeout=5)
        ver_str = raw.stdout.strip()
        return CheckResult("PASS", "uv", ver_str)
    except Exception as e:
        return CheckResult("WARN", "uv", f"error: {e}",
                           "Reinstall uv from https://docs.astral.sh/uv/getting-started/installation/.")


def check_git() -> CheckResult:
    git = shutil.which("git")
    if not git:
        return CheckResult("FAIL", "Git", "not found",
                           "Install Git 2.30+.")
    try:
        raw = subprocess.run([git, "--version"], capture_output=True, text=True, timeout=5)
        ver_str = raw.stdout.strip().split(" ")[2]
        ver = _parse_semver(ver_str)
        ok = ver >= MIN_GIT
        return CheckResult(
            status="PASS" if ok else "FAIL",
            label="Git",
            message=ver_str,
            fix=None if ok else "Install Git 2.30+.",
        )
    except Exception as e:
        return CheckResult("FAIL", "Git", f"error: {e}", "Install Git 2.30+.")


def check_vault_exists(vault_path: Optional[str]) -> CheckResult:
    if not vault_path:
        return CheckResult("SKIP", "Vault", "no path given",
                           "Set --vault or SCHIST_VAULT_PATH.")
    p = Path(vault_path)
    if p.is_dir():
        return CheckResult("PASS", "Vault", str(p))
    return CheckResult("FAIL", "Vault", f"{p} does not exist",
                       f"Create it with `schist init {p}` or set SCHIST_VAULT_PATH.")


def check_vault_is_git(vault_path: Optional[str]) -> CheckResult:
    if not vault_path:
        return CheckResult("SKIP", "Git repo", "skipped (no vault)")
    git_dir = Path(vault_path) / ".git"
    if git_dir.exists():
        return CheckResult("PASS", "Git repo", "initialized")
    return CheckResult("FAIL", "Git repo", "not a git repo",
                       f"Run `cd {vault_path} && git init`.")


# Folders that sync clients own, relative to $HOME. A trailing "*" matches
# the suffixes clients add for a second account ("Dropbox (Work)",
# "OneDrive - Org"). Library/CloudStorage holds every macOS File Provider
# client (Dropbox, Google Drive, OneDrive, Box); Mobile Documents is iCloud.
# "Sync" is the default folder of both Sync.com and Syncthing.
_SYNC_ROOTS = (
    "Dropbox", "Dropbox (*", "OneDrive", "OneDrive - *", "Google Drive",
    "My Drive", "Box", "Box Sync", "pCloud Drive", "pCloudDrive",
    "iCloudDrive", "Sync", "Nextcloud", "ownCloud", "Seafile", "MEGA",
    "MEGAsync", "Insync", "SynologyDrive", "Tresorit",
    "Library/Mobile Documents", "Library/CloudStorage",
)
# iCloud syncs these only when "Desktop & Documents Folders" is on.
_ICLOUD_OPTIONAL_ROOTS = ("Documents", "Desktop")


def _name_matches(name: str, want: str, fold: bool) -> bool:
    if fold:
        name, want = name.casefold(), want.casefold()
    if want.endswith("*"):
        return name.startswith(want[:-1])
    return name == want


def _within(path: Path, folder: Path, fold: bool) -> bool:
    """`path` is `folder` or inside it. With `fold`, path parts compare
    case-insensitively: on the default macOS filesystem `~/dropbox/vault`
    is inside `~/Dropbox`, and resolving keeps the case as typed."""
    if not fold:
        return path == folder or folder in path.parents
    want = [p.casefold() for p in folder.parts]
    return [p.casefold() for p in path.parts[:len(want)]] == want


def _existing_roots(home: Path, roots: tuple[str, ...],
                    fold: bool) -> tuple[list[tuple[Path, Path]], bool]:
    """(folder, folder with symlinks resolved) for each folder under `home`
    that one of `roots` names, and whether some parent folder could not be
    listed. `fold` compares names case-insensitively, as the default macOS
    filesystem does. Each parent is listed once."""
    found: list[tuple[Path, Path]] = []
    listings: dict[Path, Optional[list[Path]]] = {}
    unlisted = False
    for root in roots:
        parts = root.split("/")
        parent = home.joinpath(*parts[:-1])
        if parent not in listings:
            try:
                listings[parent] = list(parent.iterdir())
            except OSError:
                listings[parent] = None
        entries = listings[parent]
        if entries is None:
            unlisted = unlisted or parent == home or parent.exists()
            continue
        for entry in entries:
            if _name_matches(entry.name, parts[-1], fold):
                try:
                    found.append((entry, entry.resolve()))
                except (OSError, RuntimeError, ValueError):
                    pass
    return found, unlisted


def _root_named_in(path: Path, home: Path, roots: tuple[str, ...],
                   fold: bool) -> Optional[Path]:
    """The folder under `home` named by one of `roots` that the spelling of
    `path` puts it in, for when a folder cannot be listed."""
    try:
        rel = path.relative_to(home)
    except ValueError:
        if not fold:
            return None
        n = len(home.parts)
        if [p.casefold() for p in path.parts[:n]] != [
                p.casefold() for p in home.parts]:
            return None
        rel = Path(*path.parts[n:]) if len(path.parts) > n else Path()
    for root in roots:
        want = root.split("/")
        if len(rel.parts) >= len(want) and all(
                _name_matches(p, w, fold) for p, w in zip(rel.parts, want)):
            return home.joinpath(*rel.parts[:len(want)])
    return None


def _vault_location_paths(given: Path) -> list[Path]:
    """The vault with symlinks and `..` resolved, and its git directory
    when `.git` is a symlink or a `gitdir:` file pointing elsewhere."""
    paths = [given.resolve()]
    dotgit = given / ".git"
    try:
        if dotgit.is_symlink():
            paths.append(dotgit.resolve())
        elif dotgit.is_file():
            with open(dotgit, "rb") as f:
                head = f.read(4096).decode("utf-8", errors="replace")
            m = re.match(r"gitdir:\s*(.+)", head)
            if m:
                paths.append((given / m.group(1).strip()).resolve())
    except (OSError, RuntimeError, ValueError):
        pass
    return paths


def _folder_holding(paths: list[Path], roots: tuple[str, ...],
                    fold: bool) -> Optional[tuple[Path, Path, Path]]:
    """(folder, its resolved location, path) for the first of `paths` that
    is, or is inside, a folder under $HOME named by `roots`. Folders compare
    by their resolved location, and `paths` always holds the vault's
    resolved path, so either spelling of a symlinked $HOME and a sync folder
    moved and linked back both match. When $HOME or one of its folders
    cannot be listed, the spelling of each path decides instead."""
    home = Path.home()
    existing, unlisted = _existing_roots(home, roots, fold)
    for path in paths:
        for folder, real in existing:
            if _within(path, real, fold):
                return folder, real, path
        if unlisted:
            for h in (home, home.resolve()):
                folder = _root_named_in(path, h, roots, fold)
                if folder is not None:
                    return folder, folder, path
    return None


def check_vault_location(vault_path: Optional[str]) -> CheckResult:
    """FAIL when the vault sits inside a cloud-sync folder.

    Sync clients rewrite files under .git while git holds them, upload
    half-written objects, and leave conflict copies such as `index (1)`, so
    a synced vault corrupts sooner or later. The vault's resolved path, and
    its git directory when that lives elsewhere, are compared with the
    resolved location of each sync folder that exists under $HOME, so
    symlinks on either side and either spelling of $HOME are covered. On
    macOS, names compare case-insensitively, and a vault in ~/Documents or
    ~/Desktop WARNs.
    """
    label = "Vault location"
    if not vault_path:
        return CheckResult("SKIP", label, "skipped (no vault)")
    given = Path(os.path.expanduser(vault_path)).absolute()
    if not given.is_dir():
        return CheckResult("SKIP", label, "skipped (vault does not exist)")
    macos = sys.platform == "darwin"
    paths = _vault_location_paths(given)

    def where(path: Path) -> str:
        if path == paths[0]:
            return str(given)
        return f"the git directory of {given} ({path})"

    def folder_name(folder: Path, real: Path) -> str:
        # Only a folder that is itself a link; a symlinked $HOME (as on
        # ORCD) also makes `real` differ from `folder`.
        try:
            linked = folder.is_symlink()
        except OSError:
            linked = False
        return f"{folder} (a link to {real})" if linked else str(folder)

    hit = _folder_holding(paths, _SYNC_ROOTS, macos)
    if hit is not None:
        folder, real, path = hit
        return CheckResult(
            "FAIL", label,
            f"{where(path)} is inside the cloud-sync folder "
            f"{folder_name(folder, real)}; sync "
            "clients rewrite files under .git and leave conflict copies, "
            "which corrupts the repository",
            ("Move the vault to a folder that is not synced and point "
             "SCHIST_VAULT_PATH and your MCP config at the new path. On a "
             "spoke, run `schist sync push` first so no commit is left only "
             "in the synced copy; a fresh `schist init --spoke` clone is then "
             "the safest move." if path == paths[0] else
             "Move the git directory out of the synced folder. On a spoke, "
             "run `schist sync push`, then make a fresh `schist init --spoke` "
             "clone in a folder that is not synced and point "
             "SCHIST_VAULT_PATH and your MCP config at it. Otherwise, move "
             "the git directory next to the vault's files (replace the .git "
             "link or gitdir file with the directory itself)."),
        )
    if macos:
        hit = _folder_holding(paths, _ICLOUD_OPTIONAL_ROOTS, True)
        if hit is not None:
            folder, real, path = hit
            return CheckResult(
                "WARN", label,
                f"{where(path)} is inside {folder_name(folder, real)}, "
                "which iCloud syncs when "
                "\"Desktop & Documents Folders\" is on; a synced vault gets "
                "corrupted .git files and conflict copies",
                "If that iCloud setting is on, move the vault to a folder "
                "outside ~/Documents and ~/Desktop and point "
                "SCHIST_VAULT_PATH and your MCP config at the new path.",
            )
    return CheckResult("PASS", label, "not inside a known cloud-sync folder")


def check_schist_yaml(vault_path: Optional[str]) -> CheckResult:
    if not vault_path:
        return CheckResult("SKIP", "schist.yaml", "skipped (no vault)")
    yml = Path(vault_path) / "schist.yaml"
    if not yml.exists():
        return CheckResult("FAIL", "schist.yaml", "not found",
                           f"Run `schist init {vault_path}` to scaffold.")
    try:
        with open(yml, encoding="utf-8") as f:
            yaml.safe_load(f)
        return CheckResult("PASS", "schist.yaml", "valid")
    except Exception as e:
        return CheckResult("FAIL", "schist.yaml", f"invalid: {e}",
                           f"Fix {yml} or re-run `schist init`.")


def check_note_readability(vault_path: Optional[str]) -> CheckResult:
    """Read the indexed content on disk, including files ingest already skipped."""
    from .ingest import (
        SKIP_DIRS, _configured_content_roots, is_indexed_path, link_reaches_skipped_dir,
    )

    label = "Note readability"
    if not vault_path or not Path(vault_path).is_dir():
        return CheckResult("SKIP", label, "skipped (no vault)")
    failures = []
    try:
        vault = Path(vault_path).resolve()
        roots = _configured_content_roots(vault)
        def record_error(exc):
            failures.append(f"{exc.filename}: {exc.strerror}")

        for directory, dirs, names in os.walk(vault, onerror=record_error):
            base = Path(directory)
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS and
                       (base != vault or d.casefold() in roots)]
            for name in sorted(names):
                file = base / name
                rel = file.relative_to(vault)
                if not name.endswith(".md") or not is_indexed_path(rel, roots):
                    continue
                try:
                    resolved = file.resolve()
                    if not resolved.is_relative_to(vault) or link_reaches_skipped_dir(
                        rel, resolved.relative_to(vault)
                    ):
                        continue
                    if not _stat.S_ISREG(resolved.stat().st_mode):
                        failures.append(f"{rel}: not a regular file")
                        continue
                    with resolved.open(encoding="utf-8") as note:
                        while note.read(65536):
                            pass
                except (OSError, UnicodeError, RuntimeError) as exc:
                    failures.append(f"{rel}: {exc}")
    except (OSError, RuntimeError, ValueError) as exc:
        return CheckResult("FAIL", label, _printable(str(exc)))
    if failures:
        return CheckResult("WARN", label, f"{len(failures)} unreadable: " + "; ".join(_printable(f) for f in failures[:10]),
                           "Repair file access or encoding, then rebuild the index.")
    return CheckResult("PASS", label, "content notes readable as UTF-8")


def check_sqlite(vault_path: Optional[str], db_path: Optional[str]) -> CheckResult:
    if not vault_path:
        return CheckResult("SKIP", "SQLite", "skipped (no vault)")
    db = db_path or str(Path(vault_path) / ".schist" / "schist.db")
    if not Path(db).exists():
        return CheckResult("FAIL", "SQLite", f"{db} not found",
                           f"Run `schist-ingest --vault {vault_path} --db {db}` to rebuild.")
    try:
        conn = sqlite3.connect(db)
        try:
            docs = conn.execute("SELECT count(*) FROM docs").fetchone()[0]
            concepts = conn.execute("SELECT count(*) FROM concepts").fetchone()[0]
            edges = conn.execute("SELECT count(*) FROM edges").fetchone()[0]
        finally:
            conn.close()
        return CheckResult("PASS", "SQLite",
                           f"{docs} docs, {concepts} concepts, {edges} edges")
    except Exception as e:
        return CheckResult("FAIL", "SQLite", f"query failed: {e}",
                           f"Run `schist-ingest --vault {vault_path} --db {db}` to rebuild.")


def _configured_hooks_path(git_args: list[str], *,
                           env: Optional[dict[str, str]] = None) -> Optional[str]:
    """The raw `core.hooksPath`, for MESSAGING only — never for locating the
    directory, which is `_hooks_dir`'s job.

    Tri-state: None means unset or unreadable, `""` means set-to-empty, which
    is not the same as unset — verified against real git, an empty value runs
    no hook from .git/hooks at all. `--type=path` makes git do its own `~`
    expansion. `--get` on a multi-valued key returns the last value, which is
    also the one git honours for a single-valued key.
    """
    try:
        r = git_ops.run_git_for_path(
            ["git", *git_args, "config", "--get", "--type=path", "core.hooksPath"],
            env=env,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def _hooks_dir(git_args: list[str], base: Path, *,
               env: Optional[dict[str, str]] = None) -> tuple[Optional[Path], Optional[str], Optional[str]]:
    """Where git will ACTUALLY look for hooks: `(dir, configured, error)`.

    Exactly one git call — `rev-parse --git-path hooks` — because git already
    knows the answer and reimplementing it kept getting the answer wrong:

    - it honours `core.hooksPath`, absolute or relative, including `~`
      expansion (verified: `~/th` -> /Users/<me>/th);
    - it resolves gitfile shapes. A linked worktree, a submodule or a
      `--separate-git-dir` clone has `.git` as a FILE, so the hardcoded
      `<vault>/.git/hooks` this module used was not a directory at all: doctor
      FAILed a worktree whose hooks demonstrably run. `hooks reinstall` now
      uses this same resolution so the recommended remedy works there too;
    - it works for bare repos, so the hub uses the same code path;
    - and it FAILS LOUDLY where reading the config silently did not. `git
      config --get` exits 1 for "unset" and 128 for "I could not read this
      repo" — a non-repo directory, an unreadable config, dubious ownership
      under `safe.directory`. Collapsing those into "unset" made every hook
      check fall back to the default path, find a hook there and report PASS.
      For a check whose entire job is to say whether the ACL and the secret
      scanner are live, "I could not determine where git looks" must never
      render as PASS, so it is returned as an error instead.

    `error` non-None means unknown — callers must not PASS. `dir` None with no
    error means `core.hooksPath` is set to an empty value: git runs nothing.
    """
    configured = _configured_hooks_path(git_args, env=env)
    try:
        r = git_ops.run_git_for_path(
            ["git", *git_args, "rev-parse", "--git-path", "hooks"], env=env,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as e:
        return None, configured, f"could not run git: {e}"
    if r.returncode != 0:
        detail = (r.stderr or r.stdout).strip().splitlines()
        return None, configured, (detail[-1] if detail else f"git exited {r.returncode}")
    if configured == "":
        # rev-parse answers "./" here, but a hook does not actually run from
        # the worktree root — verified: with an empty value and an executable
        # pre-commit at the root, git ran nothing. Report it as the
        # misconfiguration it is rather than as a directory.
        return None, "", None
    out = r.stdout.strip()
    if not out:
        return None, configured, "git returned no hooks path"
    d = Path(out)
    # Output is relative to the git invocation's cwd, and these calls pass
    # -C/--git-dir rather than chdir'ing, so resolve against that same base.
    return (d if d.is_absolute() else base / d), configured, None


def _local_hooks_destination(vault: Path, hooks: Path) -> bool:
    """Allow the vault tree and the repository's own common hooks directory."""
    try:
        destination = hooks.resolve()
        if destination.is_relative_to(vault.resolve()):
            return True
        common = git_ops.run_git_for_path(
            ["git", "-C", str(vault), "rev-parse", "--git-common-dir"])
        if common.returncode or not common.stdout.strip():
            return False
        return destination == (vault / common.stdout.rstrip("\n")).resolve() / "hooks"
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return False


def _external_hooks_fix() -> str:
    return ("Configure a hooks directory inside this vault before running "
            "hooks reinstall, or integrate the schist hooks manually in the shared directory.")


def _effective_hooks_dir(vault_path: str) -> tuple[Optional[Path], Optional[str], Optional[str]]:
    """`_hooks_dir` for a spoke vault."""
    return _hooks_dir(["-C", vault_path], Path(vault_path))


def _hub_hooks_dir(hub: Path) -> tuple[Optional[Path], Optional[str], Optional[str], bool]:
    """Resolve hub hooks without mistaking the scanner's global config for
    receive-pack's.

    A local ``core.hooksPath`` applies to every user and is therefore
    authoritative.  With no local setting, a different hub owner may have a
    global redirect which doctor cannot safely inspect; resolve the repository
    default/local configuration and make the resulting uncertainty explicit.
    """
    try:
        foreign_owner = hub.stat().st_uid != os.geteuid()
    except OSError:
        foreign_owner = False
    if not foreign_owner:
        hooks_dir, configured, error = _hooks_dir(["--git-dir", str(hub)], hub)
        return hooks_dir, configured, error, False

    # Do not let an administrator's GIT_CONFIG_GLOBAL change the answer for a
    # hub owned by someone else.  A local config still remains in effect.
    clean_env = os.environ.copy()
    clean_env["GIT_CONFIG_GLOBAL"] = os.devnull
    clean_env["GIT_CONFIG_NOSYSTEM"] = "1"
    hooks_dir, configured, error = _hooks_dir(
        ["--git-dir", str(hub)], hub, env=clean_env,
    )
    return hooks_dir, configured, error, configured is None


def _executable_by_user(path: Path, uid: int) -> bool:
    """Whether ``uid`` can reach and execute *path*, independent of doctor's euid."""
    try:
        st = path.stat()
        resolved = path.resolve(strict=True)
    except OSError:
        return False
    try:
        account = pwd.getpwuid(uid)
        groups = set(os.getgrouplist(account.pw_name, account.pw_gid))
    except (KeyError, OSError):
        groups = set()

    def can_execute(mode: int, owner: int, group: int) -> bool:
        # POSIX access(2) gives uid 0 execute access when any execute bit is set.
        if uid == 0:
            return bool(mode & 0o111)
        if uid == owner:
            return bool(mode & 0o100)
        if group in groups:
            return bool(mode & 0o010)
        return bool(mode & 0o001)

    if not can_execute(st.st_mode, st.st_uid, st.st_gid):
        return False
    # Git must traverse every directory leading to the hook. Check both the
    # supplied path and the resolved target so a symlink cannot hide a private
    # directory from this check when doctor runs with more access than Git.
    for parent in set(path.absolute().parents) | set(resolved.parents):
        try:
            parent_stat = parent.stat()
        except OSError:
            return False
        if not can_execute(parent_stat.st_mode, parent_stat.st_uid, parent_stat.st_gid):
            return False
    return True


def _hook_fix(vault_path: str, hooks_dir: Optional[Path], name: str,
              configured: Optional[str], error: Optional[str] = None) -> str:
    """The remedy, which differs by cause. `hooks reinstall` follows Git's
    effective hooks path, including a core.hooksPath redirect."""
    if error:
        return (
            f"Make sure {vault_path} is a git repository readable by this user "
            f"(a non-repo path, an unreadable config, or git's safe.directory "
            f"ownership check all produce this)."
        )
    if hooks_dir is None:
        return (
            f"core.hooksPath is set to an empty string. Unset it "
            f"(`git -C {vault_path} config --unset core.hooksPath`) so git uses "
            f".git/hooks again, then `schist --vault {vault_path} hooks reinstall`."
        )
    if not _local_hooks_destination(Path(vault_path), hooks_dir):
        return _external_hooks_fix()
    hook = hooks_dir / name
    if configured:
        return (
            f"git runs hooks from {hooks_dir} (core.hooksPath = '{configured}'). "
            f"Run `schist --vault {vault_path} hooks reinstall` to install "
            "schist's hooks there."
        )
    return (
        f"Run `chmod +x {hook}` if it exists, or "
        f"`schist --vault {vault_path} hooks reinstall` to (re)install."
    )


def _hook_state(hooks_dir: Optional[Path], name: str, configured: Optional[str],
                error: Optional[str] = None, *,
                execute_as_uid: Optional[int] = None) -> tuple[str, str]:
    """Return (status, message-suffix) for one hook file.

    Existence is not enough: git silently SKIPS a hook it cannot execute, so a
    chmod -x — or a restrictive umask on checkout, an archive restore that
    dropped the mode bit, a container COPY, an editor rewriting in place — is
    indistinguishable from a working hook to anything that only stats the path.
    """
    if error:
        # Never PASS on "I don't know" — see _hooks_dir.
        return "FAIL", f"cannot determine where git looks for hooks: {error}"
    if hooks_dir is None:
        # Deliberately names no directory: this message is shared with the
        # bare-repo hub, whose hooks live at <repo>/hooks rather than
        # <repo>/.git/hooks, so the old ".git/hooks" wording was simply false
        # there (#550). The point is that NO directory is consulted.
        return "FAIL", (
            "core.hooksPath is set to an empty value — git consults no hooks "
            f"directory at all, so {name} never fires"
        )
    where = f" (via core.hooksPath '{configured}')" if configured else ""
    hook = hooks_dir / name
    if not hook.exists():
        return "FAIL", f"not installed at {hook}{where}"
    if not hook.is_file():
        return "FAIL", f"not a file: {hook}{where}"
    executable = (os.access(hook, os.X_OK) if execute_as_uid is None
                  else _executable_by_user(hook, execute_as_uid))
    if not executable:
        return "FAIL", f"installed but not executable — git skips it silently: {hook}{where}"
    return "PASS", f"installed{where}"


def check_post_commit_hook(vault_path: Optional[str]) -> CheckResult:
    """A skipped post-commit hook means auto-ingest stops and the index drifts
    from the notes with nothing to show for it (#460)."""
    label = "Post-commit hook"
    if not vault_path:
        return CheckResult("SKIP", label, "skipped (no vault)")
    hooks_dir, configured, error = _effective_hooks_dir(vault_path)
    status, msg = _hook_state(hooks_dir, "post-commit", configured, error)
    if status == "PASS":
        return CheckResult("PASS", label, msg)
    return CheckResult("FAIL", label, msg,
                       _hook_fix(vault_path, hooks_dir, "post-commit", configured, error))


def check_pre_commit_hook(vault_path: Optional[str]) -> CheckResult:
    """The pre-commit hook is the staged-secret scanner, and git skips a hook
    it cannot execute WITHOUT a word of complaint.

    #460/#530 added this check for post-commit, where the cost is a stale
    index. Here the cost is that `git commit` stops scanning for secrets and
    says nothing, so credentials land in a git-backed vault that syncs to a
    hub — the more severe half of the same defect, and it had no check at all
    (#536). `check_hooks_freshness` reads this file's version marker, which
    needs only read permission, so it reported PASS on a hook git would never
    run.
    """
    label = "Pre-commit hook"
    if not vault_path:
        return CheckResult("SKIP", label, "skipped (no vault)")
    hooks_dir, configured, error = _effective_hooks_dir(vault_path)
    status, msg = _hook_state(hooks_dir, "pre-commit", configured, error)
    if status == "PASS":
        return CheckResult("PASS", label, msg)
    return CheckResult("FAIL", label, f"{msg} — staged secrets are NOT being scanned",
                       _hook_fix(vault_path, hooks_dir, "pre-commit", configured, error))


# Match the marker line and tolerate an optional trailing `# comment` so users
# who annotate the line ("# schist-hook-version: 2  # bumped 2026-05-19") still
# parse as v2 rather than falling through to "legacy".
_HOOK_VERSION_RE = re.compile(
    r"^# schist-hook-version:\s*(\S+)\s*(?:#.*)?$", re.MULTILINE
)


class HookReadError(RuntimeError):
    """Raised when a hook file exists but cannot be read (e.g. permissions)."""


def _installed_hook_version(hook_path: Path) -> Optional[str]:
    """Read the `# schist-hook-version:` marker from an installed hook.

    Returns the version token as a string (`"2"`, `"pinned"`, etc.), None if
    the hook is missing or has no marker (legacy unversioned hook). Raises
    HookReadError when the file exists but is unreadable — that case must NOT
    collapse into "legacy" because the recommended fix (`hooks reinstall`)
    would also fail.
    """
    try:
        text = hook_path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None
    except OSError as e:
        raise HookReadError(f"cannot read {hook_path}: {e}") from e
    m = _HOOK_VERSION_RE.search(text)
    return m.group(1) if m else None


def check_hooks_freshness(vault_path: Optional[str]) -> CheckResult:
    """Compare installed pre/post-commit hooks against the canonical templates.

    Warns when a vault is running a stale hook template — e.g. a spoke that
    was init'd before the pre-commit regex was tightened (issue #103). Users
    who intentionally customized their hooks can set the version line to
    `# schist-hook-version: pinned` to silence the warning.
    """
    if not vault_path:
        return CheckResult("SKIP", "Hooks freshness", "skipped (no vault)")
    if not (Path(vault_path) / ".git").exists():
        return CheckResult("SKIP", "Hooks freshness", "skipped (not a git repo)")

    # Local import to keep this module's import graph cheap when sync.py is not
    # the entry point. sync.py imports many things including subprocess/shutil.
    from . import sync as sync_mod

    current = str(sync_mod.HOOK_VERSION)
    # The directory git actually uses, not the default (#532) — otherwise this
    # reports the version of a hook that never runs.
    hooks_dir, configured, error = _effective_hooks_dir(vault_path)
    if error or hooks_dir is None:
        status, msg = _hook_state(hooks_dir, "pre-commit", configured, error)
        return CheckResult(
            "FAIL", "Hooks freshness", msg,
            fix=_hook_fix(vault_path, hooks_dir, "pre-commit", configured, error),
        )
    stale = []
    pinned = []
    unreadable = []
    for name in ("pre-commit", "post-commit"):
        try:
            installed = _installed_hook_version(hooks_dir / name)
        except HookReadError as e:
            unreadable.append(f"{name}: {e}")
            continue
        if installed is None:
            stale.append(f"{name}: legacy (no version marker)")
        elif installed == "pinned":
            pinned.append(name)
        elif installed != current:
            stale.append(f"{name}: v{installed} (current: v{current})")

    if unreadable:
        return CheckResult(
            "FAIL", "Hooks freshness",
            "; ".join(unreadable),
            fix=(f"Check filesystem permissions on {hooks_dir}/ — schist cannot "
                 f"read the installed hooks."),
        )
    if stale:
        # Name the hook that is ACTUALLY stale (#548). The remedy used to be
        # built for "pre-commit" unconditionally, so a vault whose post-commit
        # was the stale one got instructions pointing at the other hook — and
        # under a redirect those instructions include a symlink path, which
        # made the wrong-hook version actively misleading rather than merely
        # imprecise. `stale` entries are "<name>: <detail>".
        stale_names = [entry.split(":", 1)[0] for entry in stale]
        return CheckResult(
            "WARN", "Hooks freshness",
            "; ".join(stale),
            # Under a core.hooksPath redirect, `hooks reinstall` writes to
            # .git/hooks — the one directory this check is NOT reading — so
            # the WARN could never clear no matter how many times the user ran
            # the suggested command.
            fix=_hook_fix(vault_path, hooks_dir, ", ".join(stale_names), configured),
        )
    where = f" (via core.hooksPath '{configured}')" if configured else ""
    if pinned:
        return CheckResult(
            "PASS", "Hooks freshness",
            f"current (v{current}){where}; pinned: {', '.join(pinned)}",
        )
    return CheckResult("PASS", "Hooks freshness", f"current (v{current}){where}")


def check_hooks_path(vault_path: Optional[str]) -> CheckResult:
    """Warn if `core.hooksPath` is set — schist's hooks at .git/hooks/
    are silently bypassed when this config is non-default.

    See issue #40. Common cause: user runs a pre-commit framework or
    shared team hooks under `~/.git-hooks/` and never installed schist's
    post-commit ingester / pre-commit secret guard there.
    """
    if not vault_path:
        return CheckResult("SKIP", "Hooks path", "skipped (no vault)")
    if not (Path(vault_path) / ".git").exists():
        return CheckResult("SKIP", "Hooks path", "skipped (not a git repo)")
    # Route through the shared reader so this cannot disagree with the hook
    # checks. It used to do its own `--get` + truthiness test, so a
    # core.hooksPath set to an EMPTY value made one doctor run contradict
    # itself: three checks FAILed "no hooks run" while this one reported
    # "PASS | uses default .git/hooks/".
    configured = _configured_hooks_path(["-C", vault_path])
    if configured is None:
        # Name the directory git resolves, not a literal `.git/hooks/`: for a
        # gitfile-format vault (--separate-git-dir, linked worktree) `.git` is
        # a pointer FILE and that path does not exist (#675).
        hooks_dir, _, error = _effective_hooks_dir(vault_path)
        where = str(hooks_dir) if hooks_dir is not None and not error else "the repository's own hooks directory"
        return CheckResult("PASS", "Hooks path", f"uses the default hooks directory ({where})")
    if configured == "":
        return CheckResult(
            "FAIL", "Hooks path",
            "core.hooksPath is set to an empty value — git runs no hooks at all",
            fix=f"`git -C {vault_path} config --unset core.hooksPath`, then "
                f"`schist --vault {vault_path} hooks reinstall`.",
        )
    hooks_dir, _, error = _effective_hooks_dir(vault_path)
    if error or hooks_dir is None or not _local_hooks_destination(Path(vault_path), hooks_dir):
        return CheckResult("WARN", "Hooks path", f"core.hooksPath is set to '{configured}'",
                           fix=_external_hooks_fix())
    return CheckResult(
        "WARN", "Hooks path",
        f"core.hooksPath is set to '{configured}' — Git uses that hooks directory",
        fix=(
            f"Run `schist --vault {vault_path} hooks reinstall` to install "
            f"schist's hooks into {configured}/."
        ),
    )


# Lines that plainly ignore the .schist/ runtime dir. Deliberately simple —
# exact `.schist/` / `.schist`, optionally root-anchored — NOT full gitignore
# semantics. An exotic pattern that happens to cover .schist/ still warns:
# false-warn is preferred over false-pass here.
_SCHIST_IGNORE_LINES = {".schist", ".schist/", "/.schist", "/.schist/"}


def check_stale_atomic_temps(vault_path: Optional[str]) -> CheckResult:
    """Warn when `.schist/tmp/` holds atomic-write temps orphaned by a hard kill.

    A kill between a note write and its rename leaves the temp behind (#448).
    The directory is gitignored and never synced, so they are inert and only
    use disk and inodes. Read-only: lists, never deletes.
    """
    label = "Stale write temps"
    if not vault_path:
        return CheckResult("SKIP", label, "skipped (no vault)")
    staging = _printable(str(Path(vault_path) / ".schist" / "tmp"))
    try:
        stale = find_stale_temps(vault_path)
    except OSError as e:
        return CheckResult(
            "WARN", label, f"cannot read {staging}: {_printable(str(e))}",
            "Fix the directory's permissions or type so stale temps can be checked.",
        )
    if not stale:
        return CheckResult("PASS", label, "no stale temp files in .schist/tmp/")
    shown = ", ".join(_printable(s.name) for s in stale[:5])
    more = f" and {len(stale) - 5} more" if len(stale) > 5 else ""
    return CheckResult(
        "WARN", label,
        f"{len(stale)} stale atomic-write temp file(s) in {staging}: "
        f"{shown}{more}",
        "Stop every vault writer on every host. With the writers stopped, run "
        "schist --vault <vault> cleanup-temps --writers-stopped.",
    )


_CITATION_BODY_KEYS = ("doi", "bibtex_key")
_PAPER_LIST_LIMIT = 10
# A paper note is a few KB; a larger file or yaml block is not read, so a
# pushed note cannot make doctor parse without bound.
_PAPER_NOTE_MAX = 2 << 20
_PAPER_BLOCK_MAX = 16384


class _NoAliasLoader(yaml.SafeLoader):
    """SafeLoader that refuses aliases, which are what lets a small block
    describe a huge structure."""

    def compose_node(self, parent, index):
        if self.check_event(yaml.events.AliasEvent):
            raise yaml.YAMLError("yaml alias")
        return super().compose_node(parent, index)


def _body_block_citation_keys(body: str) -> list[str]:
    """DOI / bibtex_key keys found in top-level fenced yaml blocks of a note
    body. Fences are found the way ingest finds them for the Connections
    rule, so a yaml block shown inside a longer outer fence is not counted."""
    from .ingest import _FENCE_OPEN_RE, _fence_end, normalize_newlines

    lines = normalize_newlines(body).split("\n")
    found: list[str] = []
    i = 0
    while i < len(lines):
        close = _fence_end(lines, i)
        if close is None:
            # Not a fence the connection rule accepts (an outer run with
            # fences inside it, say): still skip what a Markdown renderer
            # shows as its code, up to the closing run or the end.
            m = _FENCE_OPEN_RE.fullmatch(lines[i])
            if m is not None:
                run = m.group(2)
                i += 1
                while i < len(lines) and not (
                        lines[i].strip(" ") and set(lines[i].strip(" ")) == {run[0]}
                        and len(lines[i].strip(" ")) >= len(run)):
                    i += 1
            i += 1
            continue
        info = lines[i].strip().lstrip("`~").strip().lower()
        block = "\n".join(lines[i + 1:close])
        if info in ("yaml", "yml") and len(block) <= _PAPER_BLOCK_MAX:
            try:
                data = yaml.load(block, Loader=_NoAliasLoader)  # noqa: S506 — safe subclass
            except (yaml.YAMLError, RecursionError, ValueError):
                data = None
            if isinstance(data, dict):
                # Top-level keys only, compared case-insensitively (DOI, Bibtex_Key).
                present = {k.casefold() for k in data if isinstance(k, str)}
                found.extend(k for k in _CITATION_BODY_KEYS
                             if k in present and k not in found)
        i = close + 1
    return found


def _id_list(ids: list[str]) -> str:
    shown = ", ".join(_printable(i) for i in ids[:_PAPER_LIST_LIMIT])
    extra = len(ids) - _PAPER_LIST_LIMIT
    return f"{shown} (and {extra} more)" if extra > 0 else shown


def check_paper_citation_metadata(vault_path: Optional[str]) -> CheckResult:
    """Flag `papers/` notes whose citation metadata the index cannot see (#504).

    `paper_metadata` is filled from frontmatter only (`ingest.PAPER_FIELDS`).
    A note that carries its DOI or bibtex key in a fenced yaml block of the
    body, under a "Citation-grade metadata" heading for instance, is indexed
    with verified = 0 and no identifiers, and nothing says so. A note with no
    paper field in its frontmatter at all is invisible the same way.

    WARN on the first kind, with the note ids. The second is listed in the
    result line (PASS, or after the WARN text) so bare stubs can be
    enumerated from the files; doctor has no informational status.
    """
    label = "Paper citation metadata"
    if not vault_path:
        return CheckResult("SKIP", label, "skipped (no vault)")
    import frontmatter
    from .ingest import (
        PAPER_FIELDS, SchemaConfigError, _configured_content_roots, link_reaches_skipped_dir,
        connection_body, is_indexed_path, patch_frontmatter_flow_hashtags,
    )

    vault = Path(vault_path).resolve()
    # The directory is matched case-insensitively, as ingest matches content
    # roots, so a vault that spells it `Papers` is still checked.
    paper_dirs = sorted(
        (d for d in vault.iterdir() if d.name.casefold() == "papers" and d.is_dir()),
        key=lambda d: (d.is_symlink(), d.name),
    )
    if not paper_dirs:
        return CheckResult("SKIP", label, "no papers/ directory")
    try:
        content_roots = _configured_content_roots(vault)
    except SchemaConfigError:
        return CheckResult("SKIP", label, "could not read ingest content directories")
    if "papers" not in content_roots:
        return CheckResult("SKIP", label, "papers/ is outside the configured content directories")
    paper_dirs = [d for d in paper_dirs if d.resolve().is_relative_to(vault)]
    if not paper_dirs:
        return CheckResult("SKIP", label, "papers/ resolves outside the vault")

    body_only: list[str] = []
    bare: list[str] = []
    unreadable: list[str] = []
    scanned = 0
    seen: set[Path] = set()
    # Real directories come first, so a note reached through a symlinked
    # case variant is reported once, under its real path.
    for path in (p for d in paper_dirs for p in sorted(d.rglob("*.md"))):
        rel = path.relative_to(vault)
        if not is_indexed_path(rel, content_roots):
            continue
        try:
            resolved = path.resolve()
            if (
                not resolved.is_relative_to(vault)
                or link_reaches_skipped_dir(rel, resolved.relative_to(vault))
                or not resolved.is_file()
            ):
                continue
            if resolved in seen:
                continue
            seen.add(resolved)
            with resolved.open("rb") as note:
                data = note.read(_PAPER_NOTE_MAX + 1)
            if len(data) > _PAPER_NOTE_MAX:
                unreadable.append(rel.as_posix())
                continue
            text = patch_frontmatter_flow_hashtags(data.decode("utf-8"))
            post = frontmatter.loads(text)
        except Exception:  # noqa: BLE001 — ingest skips such a note too
            unreadable.append(rel.as_posix())
            continue
        scanned += 1
        meta = post.metadata if isinstance(post.metadata, dict) else {}
        if not any(k in meta for k in PAPER_FIELDS):
            bare.append(rel.as_posix())
        if not any(meta.get(k) for k in _CITATION_BODY_KEYS) and \
                _body_block_citation_keys(connection_body(text)):
            body_only.append(rel.as_posix())

    tail = ""
    if bare:
        tail = (f"{len(bare)} note(s) have no paper field in their "
                f"frontmatter: {_id_list(bare)}")
    if unreadable:
        tail += ("; " if tail else "") + (
            f"{len(unreadable)} unreadable note(s) skipped: {_id_list(unreadable)}")
    if body_only:
        msg = (f"{len(body_only)} note(s) keep doi/bibtex_key in a fenced yaml "
               f"block of the body, which the index does not read: "
               f"{_id_list(body_only)}")
        return CheckResult(
            "WARN", label, msg + (f"; {tail}" if tail else ""),
            "Promote the block's keys to the note's frontmatter; "
            "paper_metadata only reads frontmatter.",
        )
    msg = f"{scanned} papers/ note(s) scanned, no body-only citation metadata"
    return CheckResult("PASS", label, msg + (f"; {tail}" if tail else ""))


def check_root_gitignore(vault_path: Optional[str]) -> CheckResult:
    """Warn when the vault root's tracked .gitignore does not cover .schist/.

    #309 added `.schist/` to the root .gitignore of the hub SEED commit, so
    only vaults initialized after it get one. Already-seeded hubs (and their
    clones) never gain it automatically (#362): spoke working copies are
    retrofitted via `schist hooks reinstall` (.git/info/exclude, #354), but
    that is per-clone — only the tracked .gitignore protects every working
    copy of the vault, including the hub operator's own. Without it,
    `git status` shows the SQLite index as untracked and a broad `git add`
    can commit it.

    Applies to both hub and spoke vault roots. WARN, never FAIL: a retrofitted
    spoke's own working copy is already covered by .git/info/exclude.
    """
    label = "Root .gitignore"
    if not vault_path:
        return CheckResult("SKIP", label, "skipped (no vault)")
    if not (Path(vault_path) / ".git").exists():
        return CheckResult("SKIP", label, "skipped (not a git repo)")

    fix = (
        "Add a `.schist/` line to the vault root .gitignore and commit it. "
        "The root file is hub-owned on hub/spoke deployments: per the vault "
        "ACL, commit and push it with the hub operator's machine identity "
        "(e.g. SCHIST_IDENTITY=pi; see docs/hub-spoke-pi-hpc-laptop.md)."
    )
    gitignore = Path(vault_path) / ".gitignore"
    try:
        text = gitignore.read_text(encoding="utf-8")
    except FileNotFoundError:
        return CheckResult(
            "WARN", label,
            "no .gitignore at the vault root — .schist/ (runtime SQLite "
            "state) is not ignored; expected a line `.schist/`",
            fix,
        )
    except (OSError, UnicodeDecodeError) as e:
        # Unreadable is as suspect as missing — prefer false-warn.
        return CheckResult("WARN", label, f"cannot read {gitignore}: {e}", fix)

    if any(line.strip() in _SCHIST_IGNORE_LINES for line in text.splitlines()):
        return CheckResult("PASS", label, ".gitignore ignores .schist/")

    return CheckResult(
        "WARN", label,
        ".gitignore has no line ignoring .schist/ (runtime SQLite state); "
        "expected a line `.schist/`",
        fix,
    )


def check_ingest_available(vault_path: Optional[str]) -> CheckResult:
    if not vault_path:
        return CheckResult("SKIP", "Ingest", "skipped (no vault)")

    # Mirror the discovery logic from hooks/post-commit
    env_script = os.environ.get("SCHIST_INGEST_SCRIPT")
    if env_script and Path(env_script).exists():
        return CheckResult("PASS", "Ingest", f"SCHIST_INGEST_SCRIPT={env_script}")

    vault_script = Path(vault_path) / ".schist" / "ingest.py"
    if vault_script.exists():
        # Hand-provisioned bare-script copies must be refreshed alongside
        # slice B (#130 D3): ingest.py now imports a sibling
        # index_contract.py (like the sibling schema.sql it always needed)
        # and stamps INDEX_SCHEMA_VERSION instead of a literal 1. A stale
        # copy re-stamps the OLD version after every commit while readers
        # expect the new one, so every read triggers a full rebuild — a
        # silent ping-pong with no error anywhere.
        issues = []
        sibling_contract = vault_script.parent / "index_contract.py"
        if not sibling_contract.exists():
            issues.append("missing sibling index_contract.py")
        else:
            # #357: a sibling that EXISTS but declares an old schemaVersion is
            # the exact rebuild-loop trigger the missing-sibling check guards
            # against — the hook copy stamps the old version after every
            # commit while this installed CLI's readers expect the new one.
            # The sibling's baked-in mirror is authoritative in bare-script
            # deployments (no repo checkout, so load_index_contract falls
            # back to it); read the declared version out of that literal.
            try:
                m = re.search(
                    r"[\"']schemaVersion[\"']\s*:\s*(\d+)",
                    sibling_contract.read_text(encoding="utf-8"),
                )
            except (OSError, UnicodeDecodeError):
                m = None
            if m is None:
                # A sibling whose declared version can't be read is exactly
                # as suspect as a mismatched one — treating no-match as fine
                # let a hand-edited copy pass while the runtime stamped
                # something else entirely (#380).
                issues.append(
                    "cannot determine the schemaVersion its baked-in mirror "
                    "declares (hand-edited or truncated copy?)"
                )
            elif int(m.group(1)) != INDEX_SCHEMA_VERSION:
                issues.append(
                    f"sibling index_contract.py declares schema v{m.group(1)} "
                    f"but this installed schist expects v{INDEX_SCHEMA_VERSION}"
                )
        try:
            script_text = vault_script.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            script_text = ""
        if re.search(r"PRAGMA user_version = 1\b", script_text):
            issues.append("stamps a hardcoded user_version=1 (pre-index-contract copy)")
        # #369: the #354 revision of ingest.py imports env_utils with no inline
        # fallback, so a copy from that window breaks the post-commit hook with
        # ModuleNotFoundError on every commit unless env_utils.py was copied
        # alongside. Current copies define the env_flag fallback inline and
        # need no sibling — only flag the fallback-less window.
        if (
            "from env_utils import" in script_text
            and "def env_flag" not in script_text
            and not (vault_script.parent / "env_utils.py").exists()
        ):
            issues.append(
                "imports env_utils with no inline fallback and no sibling "
                "env_utils.py (#369) — the post-commit hook fails on every commit"
            )
        # The copy must parse `## Connections` sections with this CLI's rule,
        # or the index it builds disagrees with what the CLI and MCP server
        # write and validate. Each rule change bumps CONNECTIONS_RULE_VERSION
        # in ingest.py; a copy without the marker predates rule 2 (any line
        # starting with `## Connections` was a heading, fences were ignored).
        # A copy with a different version, older or newer, reads another rule.
        from .ingest import CONNECTIONS_RULE_VERSION
        rule = re.search(r"^CONNECTIONS_RULE_VERSION\s*=\s*(\d+)", script_text, re.MULTILINE)
        if rule is None:
            issues.append(
                "has no CONNECTIONS_RULE_VERSION, so it reads ## Connections "
                "sections with the old rule (any line starting with "
                "'## Connections', fenced code included) — refresh the hook copy"
            )
        elif int(rule.group(1)) != CONNECTIONS_RULE_VERSION:
            # Either direction is skew: an older copy indexes edges this CLI
            # does not read, a newer one (from a later schist) the reverse.
            issues.append(
                f"reads ## Connections sections with rule v{rule.group(1)} but "
                f"this installed schist uses v{CONNECTIONS_RULE_VERSION} — "
                "refresh the hook copy, or upgrade schist if the copy is newer"
            )
        if issues:
            return CheckResult(
                "WARN", "Ingest",
                f"{vault_script} is a stale hand-provisioned copy: {'; '.join(issues)}",
                "Refresh the copy from cli/schist/ (ingest.py + index_contract.py + "
                "env_utils.py + schema.sql), or delete it so the hook falls back to "
                "the installed schist-ingest. After the next index-schema bump a "
                "stale copy causes a silent rebuild loop: the post-commit hook "
                "restamps the old version, and every read rebuilds the whole index "
                "again.",
            )
        return CheckResult("PASS", "Ingest", str(vault_script))

    if shutil.which("schist-ingest"):
        return CheckResult("PASS", "Ingest", "schist-ingest on PATH")

    return CheckResult("FAIL", "Ingest", "schist-ingest not found",
                       "Set SCHIST_INGEST_SCRIPT or run `uv pip install --system -e ./cli` (or `pip install -e ./cli`).")


def check_spoke(vault_path: Optional[str]) -> CheckResult:
    if not vault_path:
        return CheckResult("SKIP", "Spoke", "skipped (no vault)")
    if not is_spoke(vault_path):
        return CheckResult("SKIP", "Spoke", "not a spoke vault")
    try:
        cfg = load_spoke_config(vault_path)
        hub = cfg.hub
        try:
            # Bytes (#709): the ref listing is never used, and a strict text
            # decode of a ref name that is not UTF-8 turned a reachable hub
            # into a "hub error" WARN. The exit code was never checked either,
            # so a hub that refused fast still read as reachable.
            r = subprocess.run(["git", "ls-remote", hub], capture_output=True, timeout=10)
            if r.returncode != 0:
                lines = r.stderr.decode("utf-8", "replace").strip().splitlines()
                detail = lines[-1] if lines else f"git ls-remote exited {r.returncode}"
                return CheckResult("WARN", "Spoke",
                                   f"identity={cfg.identity}, scope={cfg.scope}, hub unreachable: {detail}",
                                   f"Check that hub {hub} exists and this host can reach it (SSH key, network).")
            return CheckResult("PASS", "Spoke",
                               f"identity={cfg.identity}, scope={cfg.scope}, hub reachable")
        except subprocess.TimeoutExpired:
            return CheckResult("WARN", "Spoke",
                               f"identity={cfg.identity}, scope={cfg.scope}, hub timeout",
                               f"Check SSH connectivity to {hub}.")
        except Exception as e:
            return CheckResult("WARN", "Spoke",
                               f"identity={cfg.identity}, hub error: {e}",
                               f"Check that hub {hub} is reachable.")
    except Exception as e:
        return CheckResult("FAIL", "Spoke", f"invalid spoke.yaml: {e}",
                           "Re-run `schist init --spoke`.")


def _resolve_push_identity_env() -> Optional[str]:
    """Mirror hub pre-receive identity env precedence.

    Spoke pushes are authorized by the hub's pre-receive hook, which reads the
    machine/spoke identity from SCHIST_IDENTITY first, then GL_USER. Empty
    strings fall through the same way Python's `or` does in pre_receive.py.
    """
    return os.environ.get("SCHIST_IDENTITY") or os.environ.get("GL_USER") or None


def check_spoke_identity_env(vault_path: Optional[str]) -> CheckResult:
    """Fail fast when a spoke cannot identify itself to the hub.

    MCP's local ACL check can fall back to the agent owner for UX, but the hub
    cannot: a spoke push with neither SCHIST_IDENTITY nor GL_USER set is
    rejected by pre_receive.py. Doctor surfaces that launcher/config problem
    before agents accumulate local commits that only fail on background push.
    """
    label = "Spoke identity"
    if not vault_path:
        return CheckResult("SKIP", label, "skipped (no vault)")
    if not is_spoke(vault_path):
        return CheckResult("SKIP", label, "not a spoke vault")

    identity = _resolve_push_identity_env()
    if identity:
        return CheckResult("PASS", label, f"push identity resolves to '{identity}'")

    return CheckResult(
        "FAIL",
        label,
        "spoke push identity is not configured; hub pushes will be rejected",
        (
            "Set SCHIST_IDENTITY in the MCP/launcher environment, or GL_USER "
            "for gitolite-compatible deployments. This must be the spoke's "
            "machine identity from vault.yaml, not just the MCP owner."
        ),
    )


# Directories that appear in the schema's directory list but are NEVER
# expected participant write grants, so they must not be reported as ACL
# drift. `logs/` is infra-owned (rate-limit DB, audit records) and `projects/`
# is per-installation; `_build_seed_vault` in sync.py grants neither, and says
# why: "This is an ACL grant list, NOT the note-bearing-dirs list — the two
# are semantically distinct and deliberately not coupled."
#
# Module-level because BOTH acl-drift checks need the same answer — it lived
# inside _hub_expected_dirs, and the spoke-side check reaching a different
# conclusion about the same directory is the drift these checks exist to find.
_INFRA_DIRS = {"logs", "projects"}


def check_spoke_acl_drift(vault_path: Optional[str]) -> CheckResult:
    """Flag schist.yaml directories not present in this spoke's hub write grant.

    Runs only on spokes (skips standalone vaults and contexts without spoke.yaml).
    Reads schist.yaml directories, the spoke's identity from .schist/spoke.yaml,
    and the per-identity write grant from vault.yaml's access map. Reports any
    schema dir that doesn't match any of the identity's write scopes (using the
    same parent->child rule as the hub's pre-receive).
    """
    label = "Spoke ACL"

    if not vault_path:
        return CheckResult("SKIP", label, "no vault path supplied")

    vault = Path(vault_path)
    if not is_spoke(vault_path):
        return CheckResult("SKIP", label, "not a spoke")

    vault_yaml = vault / "vault.yaml"
    if not vault_yaml.exists():
        return CheckResult("SKIP", label, "no vault.yaml")

    # Identity from spoke.yaml
    try:
        cfg = load_spoke_config(vault_path)
        identity = cfg.identity
    except Exception as e:  # noqa: BLE001 — surface as SKIP so doctor never crashes
        return CheckResult("SKIP", label, f"could not read spoke.yaml: {e}")

    # Schema dirs. Two sources, and they are NOT interchangeable (#614).
    #
    # This used to read `vault/schist.yaml` directly and return SKIP on
    # FileNotFoundError, so the check was blind for every vault on the default
    # directory layout — the common case, and the one where drift is least
    # likely to be noticed. That is the bug. But the fix is only the ABSENT
    # branch: an authored `directories:` still has to be honoured as written.
    declared: Any = None
    try:
        raw = yaml.safe_load((vault / "schist.yaml").read_text(encoding="utf-8")) or {}
        # A non-dict top-level (hand-edited list/scalar) must degrade to "no
        # keys" rather than crash `.get()` — same shape as commands.py's
        # `_resolve_schema_config`, which this falls through to below.
        declared = raw.get("directories") if isinstance(raw, dict) else None
    except yaml.YAMLError:
        return CheckResult("SKIP", label, "schist.yaml is not valid YAML")
    except UnicodeDecodeError:
        return CheckResult("SKIP", label, "schist.yaml is not UTF-8")
    except OSError:
        declared = None

    if declared:
        # Authored intent, honoured in BOTH shapes exactly as before. Note
        # `_directories` cannot stand in here: it only accepts `directories`
        # as a LIST and silently substitutes the packaged default for a dict
        # — which is the canonical shape — so routing this branch through it
        # would discard an explicit config and report the default's
        # directories instead (`test_no_drift_passes` catches that).
        if isinstance(declared, dict):
            schema_dirs = [str(v).rstrip("/") for v in declared.values()]
        elif isinstance(declared, list):
            schema_dirs = [str(v).rstrip("/") for v in declared]
        else:
            return CheckResult(
                "SKIP", label,
                "schist.yaml 'directories' field is malformed")
        # No infra filter: a spoke that explicitly lists `logs:` has declared
        # it intends to write there, so an ungranted directory it asked for is
        # exactly the drift this check exists to report
        # (`test_drift_present_warns`).
    else:
        # Nothing authored — inherit the shared resolver's fallback, which is
        # what makes the check work at all for a default-layout vault. Its own
        # comment notes this path "is reached on EVERY call for a vault with
        # no schist.yaml".
        try:
            from schist.commands import _directories
            schema_dirs = _directories(str(vault))
        except (FileNotFoundError, RuntimeError) as e:
            # SchemaConfigError subclasses RuntimeError and is what a broken
            # install raises; SKIP rather than crash keeps doctor diagnostic.
            return CheckResult(
                "SKIP", label, f"could not determine directories: {e}")
        except SystemExit:
            # _resolve_schema_config prints an error and calls sys.exit(1) on
            # a syntactically invalid schist.yaml (not a RuntimeError, so the
            # clause above doesn't catch it) — SKIP rather than take the
            # whole `doctor` run down with it.
            return CheckResult(
                "SKIP", label, "schist.yaml is not valid YAML")
        # Here, and ONLY here, the infra dirs come off. The default list
        # carries `projects/` and `logs/` while `_build_seed_vault`
        # deliberately grants neither — "This is an ACL grant list, NOT the
        # note-bearing-dirs list — the two are semantically distinct and
        # deliberately not coupled." Without this, a DEFAULT hub plus a
        # DEFAULT spoke reports "no hub write grant for: projects, logs" and
        # sends the user to ask an admin for grants withheld on purpose: a
        # silent SKIP traded for a confident wrong answer on every stock
        # install.
        schema_dirs = [d for d in schema_dirs if d not in _INFRA_DIRS]

    if not schema_dirs:
        return CheckResult("SKIP", label, "no content directories to check")

    # Parse vault.yaml and resolve the identity's write grant
    try:
        from schist.acl import _scope_matches, parse_vault_yaml
        acl = parse_vault_yaml(vault_yaml)
    except Exception as e:  # noqa: BLE001
        return CheckResult("SKIP", label, f"could not parse vault.yaml: {e}")

    entry = acl.access.get(identity)
    if entry is None:
        return CheckResult(
            "WARN", label,
            f"identity '{identity}' has no access entry in vault.yaml — ask the hub admin to add one",
        )

    # Find schema dirs the identity is NOT granted write on.
    drift = [d for d in schema_dirs if not _scope_matches(entry.write, d)]
    if not drift:
        return CheckResult("PASS", label, f"identity '{identity}' is granted all schema directories")

    return CheckResult(
        "WARN", label,
        f"identity '{identity}' has no hub write grant for: {', '.join(drift)}. "
        f"Ask the hub admin to extend your write scope in vault.yaml.",
    )


def _hub_expected_dirs(hub: Path) -> list[str]:
    """Directories a hub's participants are expected to be granted.

    Prefer HEAD:schist.yaml if the hub has one; else fall back to the packaged
    default.yaml directory list. Either way, exclude infra dirs (logs/, projects/),
    which the seed deliberately does not grant (see sync.py:_build_seed_vault) —
    so they are never flagged as "missing" drift.
    """
    import subprocess

    def _dirs_from(text: str) -> list[str]:
        d = yaml.safe_load(text) or {}
        dirs = d.get("directories") or {}
        vals = dirs.values() if isinstance(dirs, dict) else dirs
        return [str(v).rstrip("/") for v in vals]

    text = _hub_file_text(hub, "schist.yaml", required=False)
    if text is not None:
        dirs = _dirs_from(text)
    else:
        # Fallback: packaged default.yaml (sibling of this module).
        default_path = Path(__file__).resolve().parent / "default.yaml"
        dirs = _dirs_from(default_path.read_text(encoding="utf-8"))

    # Infra dirs are never expected participant grants, regardless of source.
    return [d for d in dirs if d not in _INFRA_DIRS]


def check_hub_acl_drift(hub_path: Optional[str]) -> CheckResult:
    """Flag ACL drift on a bare hub: schema dirs not granted (a), and dirs that
    some participants have but others lack (b).
    """
    label = "Hub ACL drift"
    if not hub_path:
        return CheckResult("SKIP", label, "no --hub-path supplied")

    hub = Path(hub_path)
    if not (hub / "objects").is_dir():
        return CheckResult("SKIP", label, f"not a git repository: {hub_path}")

    try:
        import subprocess
        from schist.acl import _scope_matches, parse_vault_data
        text = _hub_file_text(hub, "vault.yaml")
        acl = parse_vault_data(yaml.safe_load(text))
    except Exception as e:  # noqa: BLE001 — surface as SKIP so doctor never crashes
        return CheckResult("SKIP", label, f"could not read/parse hub vault.yaml: {e}")
    try:
        expected_dirs = _hub_expected_dirs(hub)
    except Exception as e:  # noqa: BLE001 — surface as SKIP so doctor never crashes
        return CheckResult("SKIP", label, f"could not read/parse hub schist.yaml: {e}")

    names = sorted(acl.access.keys())

    # Signal (a): expected schema dir not granted to one-or-more participants.
    a_problems: list[str] = []
    for d in expected_dirs:
        missing = [n for n in names if not _scope_matches(acl.access[n].write, d)]
        if missing:
            a_problems.append(f"'{d}' not granted to: {', '.join(missing)}")

    # Signal (b): a concrete dir some participants have in write but others lack.
    name_set = set(names)
    # Candidate scopes are the concrete dirs someone names explicitly; "*" is a
    # grant of everything, not a dir anyone can be missing.
    scopes = {s for n in names for s in acl.access[n].write if s != "*"}
    b_problems: list[str] = []
    for s in sorted(scopes):
        # Both sides of the sentence are EFFECTIVE coverage, not literal
        # grants. A wildcard writer (an admin identity like pi) or a parent
        # grant (`research` covering `research/x`) covers the scope without
        # naming it, so keying off literal strings both invented "lacking"
        # participants — every hub with an admin identity WARNed on every dir
        # anyone else held, #512 — and understated who actually holds it.
        who = {n for n in names if _scope_matches(acl.access[n].write, s)}
        lacking = name_set - who
        if lacking:
            b_problems.append(f"'{s}' held by {', '.join(sorted(who))} but not {', '.join(sorted(lacking))}")

    if not a_problems and not b_problems:
        return CheckResult("PASS", label, f"{len(names)} participants, no ACL drift")

    msg_parts = a_problems + b_problems
    return CheckResult(
        "WARN", label, "; ".join(msg_parts),
        fix="Grant missing scopes from the hub host, e.g. `schist hub grant <participant> --write <dir> --hub-path <hub>`.",
    )


def _axis_dirs_from_text(text: str, name: str) -> list[str]:
    """The vault's content axes from a schist.yaml's `directories`, for both
    axis checks. Both shapes are read (the packaged default is a mapping, an
    authored one is often a list); null and non-string entries are dropped; the
    result is normalised by the loader the CLI stages and builds cones with
    (`git_ops.scope_dirs_from_config`: first path segment, unsafe names
    dropped, duplicates merged). Raises ValueError naming `name` when the text
    is not a mapping, `directories` is neither a mapping nor a list, or no
    axis is left."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        raise ValueError(f"{name} is not valid YAML") from None
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError(f"{name} is not a mapping")
    dirs = data.get("directories")
    if isinstance(dirs, dict):
        vals = list(dirs.values())
    elif isinstance(dirs, list):
        vals = dirs
    elif dirs is None:
        vals = []
    else:
        raise ValueError(f"{name} 'directories' field is malformed")
    axes = git_ops.scope_dirs_from_config(
        {"directories": [v for v in vals if isinstance(v, str)]}) or []
    if not axes:
        raise ValueError(f"{name} lists no content directories")
    return axes


def _paste_arg(s: str) -> Optional[str]:
    """`s` quoted for a shell command line, or None when it holds a character
    that is not printable: such a name is shown escaped, never as a command
    that would put the raw character on the terminal."""
    return shlex.quote(s) if _printable(s) == s else None


def _scope_names_axis(scope: str, axes: list[str]) -> bool:
    """True when a grant scope is a content axis, a path inside one, a parent
    of a nested one (`research` for `research/ai`), or the `shared`
    namespace."""
    if scope == "shared" or scope.startswith("shared/"):
        return True
    return any(scope == a or scope.startswith(a + "/") or a.startswith(scope + "/")
               for a in axes)


def check_hub_axis_grants(hub_path: Optional[str]) -> CheckResult:
    """Flag a content axis that no participant can write, and a write grant
    that names something that is not an axis.

    The axes come from HEAD:schist.yaml on the hub (the packaged list when the
    hub has none), the grants from HEAD:vault.yaml. Coverage is effective, as
    in the ACL drift check: a wildcard or parent grant covers an axis without
    naming it. Infra directories (logs, projects) are not expected to be
    granted, so they are never reported as dead, but a grant naming one is not
    a typo. `shared` and `shared/...` scopes are accepted as they are.
    """
    label = "Hub axis grants"
    if not hub_path:
        return CheckResult("SKIP", label, "no --hub-path supplied")

    hub = Path(hub_path)
    if not (hub / "objects").is_dir():
        return CheckResult("SKIP", label, f"not a git repository: {_printable(hub_path)}")

    try:
        from schist.acl import _scope_matches
        acl = _load_hub_acl(hub)
    except Exception as e:  # noqa: BLE001 — surface as SKIP so doctor never crashes
        return CheckResult(
            "SKIP", label,
            f"could not read/parse hub vault.yaml: {_printable(str(e))}")

    try:
        text = _hub_file_text(hub, "schist.yaml", required=False)
        if text is None:
            text = (Path(__file__).resolve().parent / "default.yaml").read_text(
                encoding="utf-8")
        axes = _axis_dirs_from_text(text, "schist.yaml on the hub")
    except Exception as e:  # noqa: BLE001
        return CheckResult(
            "SKIP", label,
            f"could not read the axes from hub schist.yaml: {_printable(str(e))}")

    names = sorted(acl.access.keys())
    if not names:
        return CheckResult("SKIP", label, "vault.yaml has no access entries")
    grants = {g for n in names for g in acl.access[n].write}
    named = grants - {"*"}
    uncovered = [axis for axis in axes if axis not in _INFRA_DIRS
                 and not _scope_matches(named, axis)
                 and not any(g.startswith(axis + "/") for g in named)]
    wildcard_only = uncovered if "*" in grants else []
    dead = [] if wildcard_only else uncovered

    typos: dict[str, list[str]] = {}
    for n in names:
        for s in acl.access[n].write:
            if s != "*" and not _scope_names_axis(s, axes):
                typos.setdefault(s, []).append(n)

    if not uncovered and not typos:
        return CheckResult(
            "PASS", label,
            f"every content axis has a writer and every write grant names an axis ({len(names)} participants)")

    parts: list[str] = []
    fixes: list[str] = []
    for a in wildcard_only:
        parts.append(f"axis '{_printable(a)}' has only wildcard writers")
    if wildcard_only:
        fixes.append("review whether a participant needs a named write grant inside these axes")
    for a in dead:
        parts.append(f"axis '{_printable(a)}' has no participant who can write it")
    if dead:
        fixes.append(
            "decide which participants should write the dead axes and grant each "
            "the narrowest scope that fits (see 'Adding a content axis' in "
            "docs/hub-spoke-setup.md)")
    hub_arg = _paste_arg(hub_path)
    for s_ in sorted(typos):
        who = ", ".join(_printable(n) for n in typos[s_])
        parts.append(
            f"write grant '{_printable(s_)}' (held by {who}) is not a content axis or shared/*")
        scope_arg = _paste_arg(s_)
        if scope_arg is None or hub_arg is None:
            fixes.append(
                f"remove '{_printable(s_)}' from the write list in vault.yaml by hand, "
                "or add it to schist.yaml directories")
        else:
            fixes.append(
                f"`schist hub revoke <participant> --write={scope_arg} --hub-path {hub_arg}` "
                f"if '{_printable(s_)}' is a typo, or add it to schist.yaml directories")
    return CheckResult("WARN", label, "; ".join(parts), fix="; ".join(fixes))


def check_spoke_sparse_axes(vault_path: Optional[str]) -> CheckResult:
    """Flag content axes missing from a cone-mode sparse spoke's checkout.

    A new axis added to schist.yaml is outside every existing cone, so `git
    add` refuses files under it until `git sparse-checkout add <axis>` runs.
    The expected axes are the ones `setup_sparse_checkout` puts in the cone of
    a `global` spoke; a spoke with a narrower scope has a narrower cone on
    purpose and is skipped.
    """
    label = "Spoke sparse checkout"
    if not vault_path:
        return CheckResult("SKIP", label, "no vault path supplied")
    if not is_spoke(vault_path):
        return CheckResult("SKIP", label, "not a spoke")

    try:
        cfg = load_spoke_config(vault_path)
    except Exception as e:  # noqa: BLE001
        return CheckResult(
            "SKIP", label, f"could not read spoke.yaml: {_printable(str(e))}")
    if cfg.scope != "global":
        return CheckResult(
            "SKIP", label,
            f"spoke scope '{_printable(cfg.scope)}' is not global; its cone is narrower by design")

    # The same reader as the hub check, so one file gives one axis list. An
    # unreadable file is named, not replaced by the packaged list, which would
    # let this check PASS against axes the vault does not use.
    try:
        axes = _axis_dirs_from_text(
            (Path(vault_path) / "schist.yaml").read_text(encoding="utf-8"),
            "schist.yaml")
    except FileNotFoundError:
        axes = git_ops._global_scope_dirs(vault_path)
    except (ValueError, OSError, UnicodeDecodeError) as e:
        return CheckResult(
            "SKIP", label, f"could not read schist.yaml: {_printable(str(e))}")
    cone = git_ops._sparse_cone_dirs(vault_path)
    if cone is None:
        return CheckResult(
            "SKIP", label,
            "not a cone-mode sparse checkout (or git could not list it)")

    missing = [a for a in axes if a not in cone]
    if not missing:
        return CheckResult(
            "PASS", label, f"all {len(axes)} content axes are in the sparse checkout")
    shown = ", ".join(_printable(a) for a in missing)
    vault_arg = _paste_arg(vault_path)
    axis_args = [_paste_arg(a) for a in missing]
    if vault_arg is None or None in axis_args:
        fix = ("run `git sparse-checkout add -- <axis>` in the vault for each axis "
               "named above (a name holds a character that is not printed as a command)")
    else:
        fix = (f"`git -C {vault_arg} sparse-checkout add -- " + " ".join(axis_args) + "`")
    return CheckResult(
        "WARN", label,
        f"schist.yaml axes outside this spoke's sparse checkout: {shown}; "
        "git add refuses files under them",
        fix=fix)


def check_hub_wildcard_writers(hub_path: Optional[str]) -> CheckResult:
    """Report which participants hold `write: ['*']` on a bare hub (#529).

    `check_hub_acl_drift` stopped treating a wildcard writer as drift (#512),
    which is right for an admin identity but leaves the shape unreported: a
    `'*'` writer can only arrive by hand-editing vault.yaml, since
    `schist hub grant` and `participant add` refuse to create one (it also
    authorizes editing vault.yaml over SSH). The holders are named in the
    PASS line so the shape is always visible. It is not a WARN: an admin
    identity holding `'*'` is the expected setup and a WARN would bring back
    the noise #512 removed.
    """
    label = "Hub wildcard writers"
    if not hub_path:
        return CheckResult("SKIP", label, "no --hub-path supplied")

    hub = Path(hub_path)
    if not (hub / "objects").is_dir():
        return CheckResult("SKIP", label, f"not a git repository: {hub_path}")

    try:
        acl = _load_hub_acl(hub)
    except Exception as e:  # noqa: BLE001 — surface as SKIP so doctor never crashes
        return CheckResult("SKIP", label, f"could not read/parse hub vault.yaml: {e}")

    holders = sorted(n for n, a in acl.access.items() if "*" in a.write)
    if not holders:
        return CheckResult(
            "PASS", label,
            f"no participant of {len(acl.access)} holds write '*'")
    return CheckResult(
        "PASS", label,
        f"{len(holders)} of {len(acl.access)} participants hold write '*' "
        f"(can write every directory and edit vault.yaml): {', '.join(holders)}")


def _hub_file_text(hub: Path, rel: str, *, required: bool = True) -> Optional[str]:
    """`HEAD:<rel>` from a bare hub as text.

    Read as bytes and decoded here (#709): a strict text=True decode surfaced
    as a bare UnicodeDecodeError message that did not say which file was bad.
    A missing file raises CalledProcessError when required, else returns None.
    """
    cmd = ["git", "--git-dir", str(hub), "show", f"HEAD:{rel}"]
    r = subprocess.run(cmd, capture_output=True, timeout=10)
    if r.returncode != 0:
        if not required:
            return None
        raise subprocess.CalledProcessError(r.returncode, cmd, r.stdout, r.stderr)
    try:
        return r.stdout.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ValueError(f"{rel} on the hub is not valid UTF-8 ({e})") from None


def _load_hub_acl(hub: Path):
    """Parse HEAD:vault.yaml from a bare hub. Raises on any failure."""
    from schist.acl import parse_vault_data
    return parse_vault_data(yaml.safe_load(_hub_file_text(hub, "vault.yaml")))


def _detached_head_fix(hub: Path, hub_path: str) -> str:
    """The command that points a detached HEAD back at a branch. The branch
    whose tip is HEAD's commit is named when there is exactly one, or the
    only branch when there is one; otherwise the admin picks one of the
    existing branches, of which a few are listed. Guessing `main` on a hub
    serving another branch made a WARN into a FAIL."""
    git = ["git", "--git-dir", str(hub)]
    try:
        r = subprocess.run(git + ["for-each-ref", "--format=%(objectname) %(refname)",
                                  "refs/heads/"], capture_output=True, timeout=10, check=True)
        head = subprocess.run(git + ["rev-parse", "-q", "--verify", "HEAD"],
                              capture_output=True, timeout=10).stdout.strip()
    except (subprocess.SubprocessError, OSError):
        r = None
    branches: list[tuple[bytes, str]] = []
    if r is not None:
        for line in r.stdout.splitlines():
            sha, _, ref = line.partition(b" ")
            branches.append((sha, ref.decode("utf-8", "backslashreplace")))
    at_head = [ref for sha, ref in branches if head and sha == head]
    if len(at_head) == 1 or len(branches) == 1:
        ref = at_head[0] if len(at_head) == 1 else branches[0][1]
        return f"`git --git-dir {shlex.quote(hub_path)} symbolic-ref HEAD {shlex.quote(ref)}`"
    if not branches:
        return (f"create the served branch at HEAD's commit and point HEAD at it: "
                f"`git --git-dir {shlex.quote(hub_path)} update-ref refs/heads/<branch> HEAD`, "
                f"then `git --git-dir {shlex.quote(hub_path)} symbolic-ref HEAD refs/heads/<branch>`")
    listed = ", ".join(ref for _, ref in branches[:5])
    more = f" and {len(branches) - 5} more" if len(branches) > 5 else ""
    return (f"point HEAD at the branch spokes push, one of {listed}{more}: "
            f"`git --git-dir {shlex.quote(hub_path)} symbolic-ref HEAD refs/heads/<branch>`")


def check_hub_vault_yaml(hub_path: Optional[str]) -> CheckResult:
    """Read the hub's vault.yaml exactly as its pre-receive hook does.

    The hook refuses every push while it cannot read vault.yaml (not UTF-8,
    not valid YAML or not a valid ACL, HEAD naming a branch that does not
    exist beside other branches, a broken object) and accepts every push
    unchecked when there is none. Both states
    used to read as SKIP here, so a hub that would refuse everything after
    an upgrade looked fine before it."""
    label = "Hub vault.yaml"
    if not hub_path:
        return CheckResult("SKIP", label, "no --hub-path supplied")
    hub = Path(hub_path)
    if not (hub / "objects").is_dir():
        return CheckResult("SKIP", label, f"not a git repository: {hub_path}")
    from schist.pre_receive import extract_vault_yaml_from_git
    try:
        text = extract_vault_yaml_from_git(git_dir=str(hub))
    except UnicodeDecodeError as e:
        return CheckResult(
            "FAIL", label,
            f"vault.yaml at HEAD is not valid UTF-8 ({e.reason} at byte {e.start}), so the hook "
            "refuses every push. Fix: re-encode it as UTF-8 (docs/hub-spoke-setup.md, "
            "Troubleshooting, \"REJECTED: failed to load vault.yaml\").")
    except RuntimeError as e:
        return CheckResult("FAIL", label, f"the hook refuses every push: {e}")
    except (subprocess.SubprocessError, OSError) as e:
        return CheckResult(
            "FAIL", label,
            f"the hook cannot read vault.yaml ({type(e).__name__}: a missing or broken object, "
            f"or git timing out), so it refuses every push. Fix: run "
            f"`git --git-dir {hub_path} fsck`.")
    if text is None:
        return CheckResult(
            "WARN", label,
            "no vault.yaml at HEAD: the hook accepts every push without an ACL check. "
            "Fix: commit a vault.yaml to the served branch (Step 1 of "
            "docs/hub-spoke-setup.md describes what it holds).")
    # Parsed exactly as the hook's load_acl() does; any error there refuses
    # every push, the push that would fix the file included.
    from schist.acl import parse_vault_data
    try:
        parse_vault_data(yaml.safe_load(text))
    except Exception as e:  # noqa: BLE001 — the hook refuses on any exception
        return CheckResult(
            "FAIL", label,
            f"vault.yaml at HEAD does not parse, so the hook refuses every push: "
            f"{type(e).__name__}: {e}. Fix: rewrite it on the hub (docs/hub-spoke-setup.md, "
            "Troubleshooting, \"REJECTED: failed to load vault.yaml\").")
    try:
        head = subprocess.run(["git", "--git-dir", str(hub), "symbolic-ref", "-q", "HEAD"],
                              capture_output=True, timeout=10)
    except (subprocess.SubprocessError, OSError) as e:
        # vault.yaml was read and parsed above, so a git that stalls or
        # vanishes now leaves the HEAD question open rather than answering it.
        return CheckResult(
            "WARN", label,
            f"vault.yaml at HEAD reads and parses as the hook reads it, but the detached-HEAD "
            f"check could not run ({type(e).__name__}). Fix: run "
            f"`git --git-dir {shlex.quote(str(hub_path))} symbolic-ref HEAD` by hand; a detached HEAD makes "
            "the hook refuse every ref update from an identity without '*' write.")
    if head.returncode != 0:
        return CheckResult(
            "WARN", label,
            "HEAD is detached, so the hook cannot tell which branch it serves and refuses "
            "every ref update from an identity without '*' write. Fix: "
            f"{_detached_head_fix(hub, hub_path)}.")
    return CheckResult("PASS", label, "vault.yaml at HEAD reads and parses as the hook reads it")


def check_hub_key_pinning(hub_path: Optional[str],
                          authorized_keys: Optional[str] = None) -> CheckResult:
    """Verify every hub SSH key is pinned to an identity via schist-shell.

    An un-pinned key can assert any SCHIST_IDENTITY (including a wildcard
    writer), making the whole vault.yaml ACL advisory — issue #502. FAILs on
    un-pinned keys; WARNs on participant/key mismatches and on
    require_pinned_identity being left off once all keys are pinned.
    """
    label = "Hub key pinning"
    if not hub_path:
        return CheckResult("SKIP", label, "no --hub-path supplied")

    hub = Path(hub_path)
    if not (hub / "objects").is_dir():
        return CheckResult("SKIP", label, f"not a git repository: {hub_path}")

    try:
        acl = _load_hub_acl(hub)
    except Exception as e:  # noqa: BLE001 — doctor never crashes
        return CheckResult("SKIP", label, f"could not read/parse hub vault.yaml: {e}")

    from schist.hub_keys import default_authorized_keys_path, parse_authorized_keys
    ak_path = Path(authorized_keys) if authorized_keys else default_authorized_keys_path()
    try:
        entries = parse_authorized_keys(ak_path.read_bytes().decode("utf-8"))
    except FileNotFoundError:
        return CheckResult(
            "WARN", label, f"{ak_path} not found — cannot verify key pinning",
            fix="Pass --authorized-keys <path> if the hub user's key file lives elsewhere.",
        )
    except UnicodeDecodeError:
        return CheckResult(
            "WARN", label,
            f"cannot read {ak_path}: not UTF-8 text — cannot verify key pinning",
            fix="Re-save the file as UTF-8 (sshd accepts any bytes in a comment).",
        )
    except OSError as e:
        return CheckResult("WARN", label, f"cannot read {ak_path}: {e}")

    participants = {p.name for p in acl.participants}
    unpinned = [e for e in entries if e.pinned_identity is None]
    unknown = sorted({e.pinned_identity for e in entries}
                     - participants - {None})
    keyed = {e.pinned_identity for e in entries}
    unkeyed = sorted(participants - keyed)
    enforced = acl.security.require_pinned_identity

    # Pinned entries force `schist-shell` on every connection with that key —
    # if the wrapper doesn't resolve on sshd's forced-command PATH, those
    # pushes die at exec time (#513). We can only probe THIS process's PATH,
    # which is neither a superset nor a subset of sshd's: the documented
    # install exposes the wrapper via ~/.ssh/environment (on sshd's PATH but
    # maybe not the admin's), and `sudo schist doctor` runs under secure_path.
    # So absence here is a strong smell, not proof — WARN, don't FAIL, to
    # avoid crying wolf on a correctly-configured hub. Reported alongside the
    # other signals rather than short-circuiting, so a real spoofing hole
    # (unpinned-key FAIL below) still surfaces in the same pass.
    wrapper_missing = (
        any(e.pinned_identity is not None for e in entries)
        and shutil.which("schist-shell") is None
    )

    # An un-pinned key is only a spoofing hole while enforcement is OFF —
    # once require_pinned_identity is on, pre-receive rejects its pushes, and
    # an un-pinned shell-capable key is the normal shape of the admin's own
    # login key. Severity tracks that distinction.
    if unpinned and not enforced:
        lines = ", ".join(f"line {e.line_no}" for e in unpinned)
        return CheckResult(
            "FAIL", label,
            f"{len(unpinned)} key(s) in {ak_path} lack a schist-shell forced "
            f"command ({lines}) and require_pinned_identity is off — any of "
            f"them can push as ANY identity",
            fix="Pin each pushing spoke's key (`schist hub key add "
                "<participant> --key '<line>' --hub-path <hub>`), then enable "
                "enforcement: `schist hub security require-pinned-identity on "
                "--hub-path <hub>`.",
        )

    problems: list[str] = []
    if wrapper_missing:
        problems.append(
            "`schist-shell` is not on this process's PATH — if it is also "
            "absent from sshd's forced-command PATH, every pinned push fails "
            "at exec time (install the CLI on the hub / expose the wrapper "
            "via ~/.ssh/environment or /usr/local/bin)"
        )
    if unknown:
        problems.append(f"pinned to unknown participants: {', '.join(unknown)}")
    if not enforced:
        problems.append(
            "security.require_pinned_identity is off — pre-receive still "
            "trusts client-sent SCHIST_IDENTITY"
        )
    if unpinned:
        lines = ", ".join(f"line {e.line_no}" for e in unpinned)
        problems.append(
            f"{len(unpinned)} un-pinned shell-capable key(s) ({lines}) — "
            f"enforcement rejects their pushes, but verify each is an "
            f"intentional admin login key"
        )
    if unkeyed:
        problems.append(f"participants with no pinned key: {', '.join(unkeyed)}")

    hint = _foreign_hub_owner_hint(hub, authorized_keys)
    if problems:
        return CheckResult(
            "WARN", label, "; ".join(problems) + hint,
            fix="Pin keys with `schist hub key add`, prune stale pins with "
                "`schist hub key remove`, and set security.require_pinned_identity: "
                "true in vault.yaml once every pushing spoke is pinned.",
        )
    return CheckResult(
        "PASS", label,
        f"{len(entries)} key(s) in {ak_path} pinned, enforcement on{hint}",
    )


def _foreign_hub_owner_hint(hub: Path, authorized_keys: Optional[str]) -> str:
    """Warn text when doctor scans its own user's keys but the hub belongs to
    another user (spokes SSH in as the hub owner, so THAT user's
    authorized_keys is the enforcement surface)."""
    if authorized_keys:
        return ""  # explicit path — the operator chose the surface
    try:
        if os.stat(hub).st_uid != os.geteuid():
            return (
                " [note: hub repo is owned by another user — this scanned "
                "YOUR ~/.ssh/authorized_keys; pass --authorized-keys for the "
                "hub user's file]"
            )
    except OSError:
        pass
    return ""


# sshd_config locations scanned by check_hub_sshd_acceptenv. Module-level so
# tests can point them at fixtures (SSHD_BINARY at a nonexistent path forces
# the file-scan fallback instead of the machine's real `sshd -T`).
SSHD_BINARY = "sshd"
SSHD_CONFIG_PATHS = ["/etc/ssh/sshd_config"]
SSHD_CONFIG_GLOB = "/etc/ssh/sshd_config.d/*.conf"

_ACCEPTENV_RE = re.compile(r"^\s*AcceptEnv\s+(.+)$", re.IGNORECASE | re.MULTILINE)


# Concrete dangerous variables an AcceptEnv glob is tested against (#523):
# sshd patterns support * and ?, so `AcceptEnv GIT*` forwards GIT_EXEC_PATH
# just as surely as `GIT_*` does — prefix checks alone gave globs a free pass.
_ACCEPTENV_DANGEROUS = (
    "SCHIST_IDENTITY", "SCHIST_IDENTITY_PINNED",
    "PATH", "BASH_ENV", "ENV", "HOME", "VIRTUAL_ENV",
    "LD_PRELOAD", "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES",
    "PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME",
    "GIT_EXEC_PATH", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM",
    "GIT_SSH_COMMAND", "GIT_ASKPASS",
)


def _acceptenv_offender(token: str) -> bool:
    """True if an AcceptEnv name/glob can undermine identity pinning.

    SCHIST_* fakes the identity or the pinned marker; PATH / LD_* / DYLD_* /
    PYTHON* / BASH_ENV / ENV let a client redirect what the forced command
    (or the pre-receive hook's python3) executes; HOME and VIRTUAL_ENV pass
    schist-shell's keep-list and redirect which git config and which venv
    the hook uses; GIT_* covers config/exec
    redirection — except GIT_PROTOCOL, which git's own transport uses and is
    harmless. Glob tokens are matched against _ACCEPTENV_DANGEROUS.
    """
    t = token.upper()

    def _dangerous_family(name: str) -> bool:
        # Prefix families whose EVERY member is dangerous, so a glob or exact
        # name landing in one is flagged without enumerating members.
        if name.startswith("SCHIST"):
            return True
        if name in {"PATH", "BASH_ENV", "ENV", "HOME", "VIRTUAL_ENV"}:
            return True
        if name.startswith(("LD_", "DYLD_", "PYTHON")):
            return True
        if name.startswith("GIT_") and name != "GIT_PROTOCOL":
            return True
        return False

    if "*" in t or "?" in t:
        if t == "*":
            return True
        # A glob can undermine pinning two ways: it matches a concrete
        # dangerous var (GIT* → GIT_EXEC_PATH), OR its own literal prefix
        # falls inside a dangerous family (GIT_O* → all GIT_* are dangerous,
        # even though no representative in the list happens to match). The
        # non-glob branch below relied entirely on the family check; the glob
        # branch must too, or `AcceptEnv LD_AU*` / `GIT_T*` slip through.
        import fnmatch
        if any(fnmatch.fnmatchcase(name, t) for name in _ACCEPTENV_DANGEROUS):
            return True
        literal_prefix = t.split("*", 1)[0].split("?", 1)[0]
        return literal_prefix != "" and _dangerous_family(literal_prefix)

    return _dangerous_family(t)


def _hub_hook_fix(hub: Path, hooks_dir: Optional[Path],
                  configured: Optional[str], error: Optional[str],
                  *, empty: bool = False) -> str:
    """The hub's remedy, which is NOT the spoke's (#553).

    `_hook_fix` recommends `schist --vault … hooks reinstall`, and that is
    wrong here twice over: `hooks_reinstall` writes pre-commit and post-commit
    only — it never touches pre-receive — and it hard-exits with "not a git
    repository" when `<path>/.git` is absent, which is true of every bare hub.
    So the security check was telling a hub admin to run a command that errors
    out immediately and would not have helped if it had run.

    There is also no hub-hook reinstall command to point at: the hook is
    written once by `schist init --hub` (sync.py). So say what the hook has to
    be, rather than naming a command that will not do it.
    """
    if error:
        return (
            f"Make sure {hub} is a git repository readable by this user — a "
            f"non-repo path, an unreadable config, or git's safe.directory "
            f"ownership check all produce this."
        )
    if hooks_dir is None:
        return (
            f"core.hooksPath is set to an empty value on the hub, so no hook "
            f"runs at all. Unset it: "
            f"`git --git-dir {hub} config --unset core.hooksPath`."
        )
    hook = hooks_dir / "pre-receive"
    where = (f" Git reads hooks from {hooks_dir} (core.hooksPath "
             f"'{configured}'), so the hook must be there." if configured else "")
    restore = (
        f"There is no hub-hook reinstall command — the hook is written only by "
        f"`schist init --hub` — so restore {hook} as a python3 shim that execs "
        f"`schist.pre_receive` (PRE_RECEIVE_HOOK in cli/schist/sync.py)"
    )
    if empty:
        # The verdict for this branch is "executable but EMPTY". Leading with
        # `chmod +x` told the admin to do the one thing the check had just
        # confirmed was already done — the #553 defect (a remedy naming an
        # action that cannot fix the condition) in a softer form, in the same
        # function that fixed it. Lead with the action that matches the cause
        # and drop the chmod entirely: the bit is already set (#572).
        return f"{restore}. Its current contents are empty, which exits 0 and accepts every push.{where}"
    return (
        f"`chmod +x {hook}` if it exists. {restore} and make it "
        f"executable.{where}"
    )


def check_hub_pre_receive_hook(hub_path: Optional[str]) -> CheckResult:
    """The hub's pre-receive hook IS the write ACL. If git skips it, there
    isn't one.

    Git ignores a hook that is not executable and **continues** — for a spoke's
    post-commit that costs a stale index (#460), but here it means the push is
    ACCEPTED with no identity check, no scope check and no rate limit. The
    entire vault.yaml ACL stops existing, and the only signal is an advice line
    emitted by receive-pack on the HUB — so `advice.ignoredHook=false` in the
    hub's config (or the hub user's global config) silences it for every spoke
    at once, while a pusher passing `-c advice.ignoredHook=false` cannot
    suppress it at all. Both verified. Reproduced on real git: an
    out-of-scope push that was rejected with the bit set moves the ref without
    it. Everything #502/#511/#519/#524 built rests on this hook running.

    The exec bit is not carried by every path that puts a file in place — an
    archive restore that drops modes, an scp from a filesystem without the bit,
    a container COPY, an editor writing in place, a manual redeploy. Nothing on
    the hub notices, and nothing on a spoke notices either: pushes just start
    succeeding.
    """
    label = "Hub pre-receive hook"
    if not hub_path:
        return CheckResult("SKIP", label, "no --hub-path supplied")

    hub = Path(hub_path)
    if not (hub / "objects").is_dir():
        return CheckResult("SKIP", label, f"not a git repository: {hub_path}")

    # Bare repos keep hooks at <repo>/hooks; a non-bare hub would use
    # <repo>/.git/hooks.  More importantly, receive-pack runs as the hub
    # owner, not necessarily as the administrator running doctor (#546).
    # os.access() would answer for the latter and can turn a mode-0700 hook
    # owned by root into a false PASS while the hub account skips it.
    try:
        hub_uid = hub.stat().st_uid
    except OSError as e:
        return CheckResult("FAIL", label, f"cannot stat hub owner: {e}")
    hooks_dir, configured, error, config_uncertain = _hub_hooks_dir(hub)
    status, msg = _hook_state(
        hooks_dir, "pre-receive", configured, error,
        execute_as_uid=hub_uid,
    )
    if status != "PASS":
        return CheckResult(
            "FAIL", label,
            f"{msg} — every push is accepted with NO ACL, identity or rate-limit check",
            _hub_hook_fix(hub, hooks_dir, configured, error),
        )

    # The exec bit is necessary but not sufficient. The threat list above —
    # an archive restore, an scp, a container COPY, a manual redeploy — causes
    # TRUNCATION at least as often as mode loss, and truncation is the worse
    # half: garbage content fails closed (the shell errors, git reports
    # "pre-receive hook declined"), while an EMPTY script exits 0 and the push
    # is accepted. Verified on real git: a 0-byte mode-755 pre-receive moves
    # the ref. The spoke side already inspects content via the version marker;
    # the hub side inspected none.
    hook = hooks_dir / "pre-receive"
    try:
        body = hook.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return CheckResult(
            "FAIL", label, f"executable but unreadable: {hook} ({e})",
            "Check filesystem permissions — schist cannot verify the hook's contents.",
        )
    if not body.strip():
        return CheckResult(
            "FAIL", label,
            f"executable but EMPTY: {hook} — it exits 0, so every push is "
            f"accepted with NO ACL check",
            _hub_hook_fix(hub, hooks_dir, configured, None, empty=True),
        )
    if "pre_receive" not in body:
        return CheckResult(
            "WARN", label,
            f"executable but does not reference schist.pre_receive: {hook} — "
            f"schist's ACL may not be enforced",
            "Confirm this hook invokes `schist.pre_receive`, or reinstall the hub hook.",
        )
    if config_uncertain:
        return CheckResult(
            "WARN", label,
            f"{msg} (evaluated for hub owner uid {hub_uid}; the hub user's "
            "global Git config was not inspected, so its core.hooksPath could "
            "select a different hook directory)",
            "Run `schist doctor --hub-path …` as the hub user to verify that "
            "user's global core.hooksPath as well.",
        )
    return CheckResult("PASS", label, msg)


def check_hub_sshd_acceptenv(hub_path: Optional[str]) -> CheckResult:
    """Warn if sshd forwards client env vars that can undermine key pinning.

    Key pinning overrides a forwarded SCHIST_IDENTITY, but an AcceptEnv that
    matches SCHIST_IDENTITY_PINNED would let a client fake the pinned marker
    on any *un*-pinned key, and PATH/LD_*/GIT_* forwarding can redirect what
    the forced command executes, so the checks belong together (#502).

    Prefers `sshd -T` (the EFFECTIVE config — resolves Include and Match
    blocks); falls back to scanning the config files, which misses non-default
    Include targets.
    """
    label = "Hub sshd AcceptEnv"
    if not hub_path:
        return CheckResult("SKIP", label, "no --hub-path supplied")

    # Effective config first: `sshd -T` needs root (host keys), so it
    # usually fails for a non-root doctor run — that's fine, fall through.
    offenders: list[str] = []
    try:
        eff = subprocess.run([SSHD_BINARY, "-T"], capture_output=True,
                             **git_ops._GIT_TEXT, timeout=10)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        eff = None
    if eff is not None and eff.returncode == 0:
        for m in _ACCEPTENV_RE.finditer(eff.stdout):
            bad = [p for p in m.group(1).split() if _acceptenv_offender(p)]
            if bad:
                offenders.append(f"sshd -T: acceptenv {' '.join(bad)}")
        scanned_desc = "effective config (sshd -T)"
        scanned = 1
    else:
        import glob as _glob
        paths = [Path(p) for p in SSHD_CONFIG_PATHS]
        paths += [Path(p) for p in sorted(_glob.glob(SSHD_CONFIG_GLOB))]
        scanned = 0
        for path in paths:
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except (FileNotFoundError, PermissionError, OSError):
                continue
            scanned += 1
            for m in _ACCEPTENV_RE.finditer(text):
                bad = [p for p in m.group(1).split() if _acceptenv_offender(p)]
                if bad:
                    offenders.append(f"{path}: AcceptEnv {' '.join(bad)}")
        scanned_desc = f"{scanned} config file(s); Include/Match not resolved"

    if scanned == 0:
        return CheckResult("SKIP", label, "no readable sshd_config found")
    if offenders:
        return CheckResult(
            "WARN", label,
            "sshd forwards client env that can undermine identity pinning: "
            + "; ".join(offenders),
            fix="Remove the flagged names from AcceptEnv in sshd_config "
                "(GIT_PROTOCOL alone is fine) — pinned keys get their identity "
                "from schist-shell, not the client — then `systemctl reload sshd`.",
        )
    return CheckResult("PASS", label, f"no risky AcceptEnv in {scanned_desc}")


def _auto_detect_mcp_path() -> Optional[str]:
    """The MCP server's `dist/index.js`, found the way
    `init --print-mcp-config` finds it (schist.mcp_locate): a source checkout,
    else the npm global install. None when neither has it."""
    from schist.mcp_locate import find_mcp_server_entry
    return find_mcp_server_entry()


def _mcp_config_candidates(vault_path: Optional[str]) -> list[Path]:
    """Every known MCP client config file, in discovery order."""
    candidates = [
        # Claude Code (active product) stores user-scope MCP servers here.
        # Same `mcpServers` shape as Claude Desktop, different path.
        Path.home() / ".claude.json",
        # Claude Desktop / settings.json paths (legacy and project-scoped).
        Path.home() / ".claude" / "settings.json",
        Path.home() / ".claude" / "settings.local.json",
        Path.home() / "Library" / "Application Support" / "Claude"
        / "claude_desktop_config.json",
        # Claude Science keeps its own registry, in a DIFFERENT shape
        # (`{"servers": [...]}`, a list with per-entry "name"). It was
        # invisible to every doctor check until #560 — which is why the client
        # that kept breaking was also the one nothing validated.
        Path.home() / ".claude-science" / "mcp" / "local-mcp.json",
        Path.home() / ".cursor" / "mcp.json",
        # OpenCode V2: global config, MCP servers under `mcp.servers`, and
        # per-entry field names unlike any Claude shape (`command` is a
        # list, env is `environment`). #851.
        _opencode_config_path(),
    ]
    # Claude Code reads $CLAUDE_CONFIG_DIR/.claude.json when that is set.
    claude_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if claude_dir:
        candidates.insert(0, Path(os.path.expanduser(claude_dir)) / ".claude.json")
    if vault_path:
        candidates.append(Path(vault_path) / ".claude" / "settings.json")
        candidates.append(Path(vault_path) / ".claude" / "settings.local.json")
    return candidates


def _opencode_config_path() -> Path:
    """OpenCode's global config: $XDG_CONFIG_HOME/opencode/opencode.json,
    else ~/.config/opencode/opencode.json."""
    xdg = os.environ.get("XDG_CONFIG_HOME") or None
    base = Path(os.path.expanduser(xdg)) if xdg else Path.home() / ".config"
    files = [base / "opencode" / name for name in _OPENCODE_FILENAMES]
    return next((path for path in reversed(files) if path.is_file()), files[1])


_OPENCODE_FILENAMES = ("config.json", "opencode.json", "opencode.jsonc")


_JSON_STRING = r'"(?:[^"\\]|\\.)*"'
_JSONC_COMMENTS = re.compile(_JSON_STRING + r"|//[^\r\n]*|/\*.*?\*/", re.DOTALL)
_JSONC_TRAILING = re.compile(_JSON_STRING + r"|,(?=\s*[}\]])")


def _parse_client_json(path: Path, text: str) -> Any:
    selected = _opencode_config_path()
    opencode = path.parent == selected.parent and path.name in _OPENCODE_FILENAMES
    if opencode:
        # Both OpenCode filenames accept JSONC. Keep URLs and quoted strings intact.
        text = _JSONC_COMMENTS.sub(lambda m: " " if m[0][0] == "/" else m[0], text)
        text = _JSONC_TRAILING.sub(lambda m: "" if m[0] == "," else m[0], text)
    data = json.loads(text)
    if not opencode:
        return data
    lower = _OPENCODE_FILENAMES[:_OPENCODE_FILENAMES.index(path.name)]
    base = next((path.with_name(name) for name in reversed(lower) if path.with_name(name).is_file()), None)
    if base is None:
        return data

    def merge(old: Any, new: Any) -> Any:
        if not isinstance(old, dict) or not isinstance(new, dict):
            return new
        result = old.copy()
        for key, value in new.items():
            result[key] = merge(old.get(key), value)
        return result

    return merge(_read_client_json(base), data)


def _read_client_json(path: Path) -> Any:
    data = _read_regular_file(path, _MCP_CONFIG_MAX)
    return _parse_client_json(path, data.decode("utf-8")) if data is not None else None


def _opencode_server_block(mcp: Any) -> dict:
    """The server entries of an OpenCode `mcp` value: the V2 `servers`
    wrapper, else the compat shape that puts the names directly under
    `mcp`, where `timeout` and other settings sit beside them and only a
    dict with a `type` or a `command` is a server."""
    if not isinstance(mcp, dict):
        return {}
    block = mcp.get("servers")
    if isinstance(block, dict):
        return block
    return {
        k: v for k, v in mcp.items()
        if isinstance(v, dict) and (v.get("type") is not None or "command" in v)
    }


def _opencode_not_started(cfg: dict) -> bool:
    """Whether OpenCode would leave this entry unstarted: `disabled: true`
    (V2) or `enabled: false` (the older spelling)."""
    return (cfg.get("disabled", False) is True
            or cfg.get("enabled", True) is False)


def _normalize_mcp_entry(cfg: dict) -> dict:
    """Map an OpenCode-shaped MCP entry onto the shape doctor reads
    (Claude-style: `command` one program string, `args` list, `env` dict).

    OpenCode V2 stores the whole command as a list under `command` and the
    server's variables under `environment`; nothing downstream understands
    those names. Claude and Cursor entries have neither a list `command` nor
    an `environment` block and pass through unchanged. Returns a copy: the
    parsed-file cache is shared across callers within one run and must not
    be mutated (visible half-way between the entry discovery that
    normalizes and the vault-access read that would otherwise normalize
    again, or worse).
    """
    command = cfg.get("command")
    environment = cfg.get("environment")
    if not isinstance(command, list) and not isinstance(environment, dict):
        return cfg
    out = dict(cfg)
    if (isinstance(command, list) and command
            and all(isinstance(c, str) for c in command)):
        out["command"] = command[0]
        rest = command[1:]
        out["args"] = [
            *rest,
            *(out["args"] if isinstance(out.get("args"), list) else []),
        ]
    if isinstance(environment, dict):
        out["env"] = environment
    return out


def _looks_like_schist_entry(cfg: dict) -> bool:
    args = cfg.get("args")
    if not isinstance(args, list):
        return False
    return any("schist" in str(a) or "dist/index.js" in str(a) for a in args)


def _discover_mcp_schist_entries(
    vault_path: Optional[str],
    *,
    include_malformed: bool = False,
) -> list[tuple[Path, str, Any]]:
    """All schist MCP entries across every known client config.

    Returns (config_path, entry_name, entry) tuples in candidate-file order.
    Callers that audit every registered client (check_mcp_cli_spawn,
    check_memory_db_path) use the whole list; check_mcp_config wants only the
    first and takes [0]. The third element is typed `Any`, not `dict`, because
    `include_malformed=True` can yield a non-dict entry — see below.

    Asymmetry worth knowing: `include_malformed` can only ever surface a
    malformed entry from the `{"mcpServers": {...}}` shape, where the KEY
    carries the name. In the `{"servers": [...]}` shape the name lives inside
    the object, so a `null` list element carries nothing that identifies it as
    a schist entry at all — there is no way to report it as "your schist entry
    is malformed" rather than absent. That is inherent to the format, not an
    oversight.

    Every level is shape-guarded: a settings file can be valid JSON that is
    `null`, a list, a scalar, or carry a null server entry (mid-write
    truncation, hand edit). run_doctor has no per-check exception shield, so
    an unguarded .get()/.items() here aborts the WHOLE run (#437, #441).
    """
    found: list[tuple[Path, str, dict]] = []

    # `include_malformed` surfaces an entry that EXISTS under a schist name but
    # is not a JSON object (`{"mcpServers": {"schist": null}}` — a mid-write
    # truncation or hand edit). Callers that go on to read `cfg["env"]` must
    # keep the default and never see one; check_mcp_config asks for them so it
    # can say "your schist entry is malformed" instead of the flatly wrong "no
    # schist entry found". Without this the two callers cannot share one
    # parser, and not sharing it is what #569 was (#561 shared the FILE LIST
    # and claimed to have shared the parsing).
    for c in _mcp_config_candidates(vault_path):
        try:
            if not c.exists():
                continue
            data = _read_client_json(c)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue

        servers = data.get("mcpServers")
        if isinstance(servers, dict):
            # An entry literally named "schist" outranks one merely matched on
            # its args, within the same file. Preserved from the pre-#569
            # check_mcp_config, which tested the exact key before scanning.
            ordered = sorted(servers.items(), key=lambda kv: kv[0] != "schist")
            for name, cfg in ordered:
                if not isinstance(cfg, dict):
                    if include_malformed and name == "schist":
                        found.append((c, str(name), cfg))
                    continue
                # An entry whose command proves it is another program (a
                # filesystem server on ~/schist-vault matches the loose args
                # test) is not schist; check_vault_access agrees.
                if ((name == "schist" or _looks_like_schist_entry(cfg))
                        and _schist_evidence(cfg) is not False):
                    found.append((c, str(name), cfg))

        # OpenCode V2: `{"mcp": {"servers": {name: entry}}}`; the V1 compat
        # spelling puts the names directly under `mcp` (the published schema
        # still accepts it, and a machine that migrated cannot be told from a
        # config that never named the wrapper). Entries are normalized BEFORE
        # the shape tests, which all read the Claude field names (#851). A
        # `disabled` entry is never started by the client, so doctor skips it
        # the way `_all_mcp_servers` skips an `enabled: false` one.
        mcp = data.get("mcp")
        if isinstance(mcp, dict):
            block = _opencode_server_block(mcp)
            ordered = sorted(block.items(), key=lambda kv: kv[0] != "schist")
            for name, raw in ordered:
                if not isinstance(raw, dict):
                    if include_malformed and name == "schist":
                        found.append((c, str(name), raw))
                    continue
                if _opencode_not_started(raw):
                    continue
                cfg = _normalize_mcp_entry(raw)
                if ((name == "schist" or _looks_like_schist_entry(cfg))
                        and _schist_evidence(cfg) is not False):
                    found.append((c, str(name), cfg))

        # Claude Science's list-of-servers shape.
        server_list = data.get("servers")
        if isinstance(server_list, list):
            for cfg in server_list:
                if not isinstance(cfg, dict):
                    continue
                name = cfg.get("name")
                name = str(name) if isinstance(name, (str, int)) else "(unnamed)"
                if (("schist" in name or _looks_like_schist_entry(cfg))
                        and _schist_evidence(cfg) is not False):
                    found.append((c, name, cfg))
    return found


_SCHIST_PACKAGE = "@schist/mcp-server"
_SCHIST_NPM_SPEC = re.compile(r"@schist/mcp-server(@[^/\s]+)?")
# Only for an entry whose own command cannot tell (a wrapper script, or a
# build missing from this machine): the names `schist print-mcp-config`
# and people give it.
_SCHIST_ENTRY_NAME = re.compile(r"schist([-_ ].*)?", re.IGNORECASE)
_PACKAGE_RUNNERS = frozenset({"npx", "bunx", "pnpx"})
# npx options that take a value, so the value is not taken for the package.
_NPX_VALUE_OPTIONS = frozenset({
    "--registry", "--cache", "--userconfig", "--prefix", "--node-options",
    "-c", "--call", "--loglevel", "-w", "--workspace",
})
_SCRIPT_SUFFIXES = (".js", ".mjs", ".cjs", ".ts", ".mts")
_NODE_RUNNERS = frozenset({"node", "nodejs", "bun", "tsx", "ts-node"})
# schist's server is a Node program, so an entry run by one of these is not it.
_NON_NODE_RUNNERS = frozenset({
    "docker", "podman", "python", "python3", "uv", "uvx", "pipx", "java",
    "ruby", "go", "cargo", "dotnet", "php", "perl",
})


def _read_regular_file(path: Path, limit: int) -> Optional[bytes]:
    """The bytes of `path` when it is a regular file, or None when it is
    something else (a FIFO, a device such as /dev/zero, a directory). The
    file is opened non-blocking and checked with fstat, so none of those can
    hang doctor or fill its memory, whatever a cloned repo links them to.
    Raises ValueError when the file is larger than `limit` bytes."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not _stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks: list[bytes] = []
        size = 0
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                return b"".join(chunks)
            size += len(chunk)
            if size > limit:
                raise ValueError(f"larger than {limit} bytes")
            chunks.append(chunk)
    finally:
        os.close(fd)


# Large enough for a Claude Code ~/.claude.json with a long history.
_MCP_CONFIG_MAX = 64 << 20


def _package_name_above(script: Path) -> Optional[str]:
    """`name` from the nearest package.json above `script` that has one."""
    for d in list(script.parents)[:4]:
        try:
            raw = _read_regular_file(d / "package.json", 1 << 20)
            data = json.loads(raw) if raw is not None else None
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("name"), str):
            return data["name"]
    return None


def _runner_name(command: str) -> str:
    base = os.path.basename(command).lower()
    for ext in (".exe", ".cmd", ".bat"):
        if base.endswith(ext):
            return base[: -len(ext)]
    return base


def _schist_evidence(cfg: dict) -> Optional[bool]:
    """Whether what an MCP entry runs proves it is schist's server (True) or
    some other program (False), or cannot tell (None: a wrapper script, or a
    script that is missing here or has no package.json above it).

    npx-style runners: the package run (`-p`/`--package` values, else the
    first non-option argument) must be exactly `@schist/mcp-server`. Node
    runners, or a `.js` command: the script's package.json must name it.
    """
    try:
        command = cfg.get("command")
        if not isinstance(command, str):
            return None
        command = os.path.expanduser(_expand_mcp_vars(command, None)[0])
        args = cfg.get("args")
        args = [os.path.expanduser(_expand_mcp_vars(a, None)[0])
                for a in (args if isinstance(args, list) else [])
                if isinstance(a, str)]
        runner = _runner_name(command)
        if runner in _PACKAGE_RUNNERS:
            packages: list[str] = []
            positional: list[str] = []
            it = iter(args)
            for a in it:
                if a in ("-p", "--package"):
                    packages.append(next(it, ""))
                elif a.startswith("--package="):
                    packages.append(a.split("=", 1)[1])
                elif a in _NPX_VALUE_OPTIONS:
                    next(it, None)
                elif not a.startswith("-"):
                    positional.append(a)
            if not packages and positional:
                if positional[0] in _NODE_RUNNERS and len(positional) > 1:
                    # `npx tsx <script>`: the script decides.
                    return _script_evidence(positional[1])
                packages = [positional[0]]
            return bool(packages) and all(
                _SCHIST_NPM_SPEC.fullmatch(p) for p in packages)
        if runner in _NON_NODE_RUNNERS:
            return False
        script = None
        if command.endswith(_SCRIPT_SUFFIXES):
            script = command
        elif runner in _NODE_RUNNERS:
            script = next((a for a in args if not a.startswith("-")
                           and a.endswith(_SCRIPT_SUFFIXES)), None)
        if script is None:
            # Another executable, perhaps a launcher (`env`, `singularity
            # exec <image>`) running a script: the first script argument
            # decides, whatever comes before it.
            script = next((a for a in args if not a.startswith("-")
                           and a.endswith(_SCRIPT_SUFFIXES)), None)
            if script is not None:
                evidence = _script_evidence(script)
                if evidence is None and not script.endswith(
                        "mcp-server/dist/index.js"):
                    # A launcher running some other script that cannot be
                    # identified here (inside a container image, say).
                    return False
                return evidence
            # No script at all. It may be a wrapper that starts schist (a
            # shell script, one named for schist, or one given schist's
            # env); otherwise it is another program, such as an installed
            # `mcp-server-filesystem`.
            env = cfg.get("env")
            if ("schist" in runner or command.endswith((".sh", ".bash", ".zsh"))
                    or (isinstance(env, dict) and "SCHIST_VAULT_PATH" in env)):
                return None
            return False
        return _script_evidence(script)
    except (OSError, RuntimeError, ValueError, UnicodeError):
        return None


def _script_evidence(script: str) -> Optional[bool]:
    """Whether the package.json above `script` names schist's package, or
    None when the script is missing or has no package.json above it."""
    try:
        path = Path(script)
        if not path.is_file():
            return None
        name = _package_name_above(path.resolve())
        return None if name is None else name == _SCHIST_PACKAGE
    except (OSError, RuntimeError, ValueError, UnicodeError):
        return None


def _is_schist_server(name: str, cfg: dict) -> bool:
    """Whether an MCP entry is schist's own server.

    Decided by what it runs (_schist_evidence), whatever the entry is
    called. Only when that cannot tell does the name decide: `schist`,
    `schist-*`, `schist_*` or `schist <word>`, together with
    SCHIST_VAULT_PATH in its env or a `mcp-server/dist/index.js` script.
    _looks_like_schist_entry is too loose for this check: it accepts any
    arg containing "schist", which a vault path such as ~/schist-vault does.
    """
    evidence = _schist_evidence(cfg)
    if evidence is not None:
        return evidence
    if not _SCHIST_ENTRY_NAME.fullmatch(name.strip()):
        return False
    env = cfg.get("env")
    if isinstance(env, dict) and "SCHIST_VAULT_PATH" in env:
        return True
    args = cfg.get("args")
    strings = [cfg.get("command"), *(args if isinstance(args, list) else [])]
    return any(isinstance(s, str) and s.endswith("mcp-server/dist/index.js")
               for s in strings)


@dataclass
class _McpServer:
    where: str
    name: str
    cfg: dict
    # The folder the client starts this server in, when the config says
    # (a project's own config file, or Claude Code local scope).
    project: Optional[Path]
    # An OpenCode entry: its variables are `{env:NAME}`, and `$NAME` is
    # passed on as written.
    opencode: bool = False


def _all_mcp_servers(
    vault_path: Optional[str],
) -> tuple[list[_McpServer], int, list[str]]:
    """Every MCP server entry the clients would start, from every client
    config doctor knows of.

    Returns (servers, number of config files read, files that exist but
    cannot be parsed). A file that cannot be read at all is skipped: the
    client, running as the same user, cannot read it either. Read, besides
    _mcp_config_candidates:
    - Claude Code local scope (`projects.<path>.mcpServers`), and project
      scope: `.mcp.json` in each project folder and every folder above it,
      as Claude Code loads them, minus `disabledMcpjsonServers`;
    - `${CODEX_HOME:-~/.codex}/config.toml`, and `.codex/config.toml` in
      projects Codex trusts; servers with `enabled = false` are skipped;
    - `.cursor/mcp.json` in the vault and each project Claude Code lists.
    Projects for .mcp.json are the vault and every project Claude Code
    lists; for .codex/config.toml, every project Codex trusts.
    Every level is shape-guarded, as in _discover_mcp_schist_entries (#437,
    #441).
    """
    servers: list[_McpServer] = []
    unreadable: list[str] = []
    parsed: dict[str, Any] = {}

    counted: set[str] = set()

    def load(path: Path, count: bool = True) -> Any:
        try:
            key = str(path.resolve())
        except (OSError, RuntimeError, ValueError):
            return None
        if count:
            counted.add(key)
        if key in parsed:
            return parsed[key]
        parsed[key] = None
        try:
            raw = _read_regular_file(path, _MCP_CONFIG_MAX)
        except ValueError:
            unreadable.append(f"{_printable(str(path))} (too large to check)")
            return None
        except OSError:
            return None
        if raw is None:
            return None
        try:
            text = raw.decode("utf-8")
            if path.suffix == ".toml":
                import tomllib
                parsed[key] = tomllib.loads(text)
            else:
                parsed[key] = _parse_client_json(path, text)
        except Exception:
            unreadable.append(f"{_printable(str(path))} (cannot be parsed)")
        return parsed[key]

    def add_map(where: str, block: Any, project: Optional[Path],
                skip: frozenset = frozenset(), opencode: bool = False) -> None:
        if isinstance(block, dict):
            for name, cfg in block.items():
                # Claude Code local scope uses `enabled`, OpenCode `disabled`
                # (#851); a not-started server cannot read anything.
                if not isinstance(cfg, dict):
                    continue
                if (cfg.get("enabled", True) is False
                        or cfg.get("disabled", False) is True):
                    continue
                if str(name) in skip:
                    continue
                servers.append(_McpServer(
                    where, str(name), _normalize_mcp_entry(cfg), project,
                    opencode))

    def as_path(key: Any) -> Optional[Path]:
        if not isinstance(key, str):
            return None
        try:
            return Path(os.path.expanduser(key))
        except (RuntimeError, ValueError):
            return None

    def real(p: Path) -> Path:
        try:
            return p.resolve()
        except (OSError, RuntimeError, ValueError):
            return p

    vault = as_path(vault_path) if vault_path else None
    claude_projects: dict[Path, frozenset] = {}
    codex_trusted: set[Path] = set()
    for c in _mcp_config_candidates(vault_path):
        data = load(c)
        if not isinstance(data, dict):
            continue
        project = vault if vault is not None and c.parent == vault / ".claude" else None
        add_map(str(c), data.get("mcpServers"), project)
        # OpenCode V2: MCP servers under `mcp.servers` (V1 compat: directly
        # under `mcp`), #851. add_map normalizes the per-entry fields.
        if c == _opencode_config_path():
            add_map(str(c), _opencode_server_block(data.get("mcp")), project,
                    opencode=True)
        else:
            add_map(str(c), _opencode_server_block(data.get("mcp")), project)
        server_list = data.get("servers")
        if isinstance(server_list, list):
            for cfg in server_list:
                if not isinstance(cfg, dict):
                    continue
                name = cfg.get("name")
                name = str(name) if isinstance(name, (str, int)) else "(unnamed)"
                servers.append(_McpServer(str(c), name, cfg, project))
        local = data.get("projects")
        if isinstance(local, dict):
            for key, pcfg in local.items():
                root = as_path(key)
                if root is None:
                    continue
                disabled = frozenset()
                if isinstance(pcfg, dict):
                    off = pcfg.get("disabledMcpjsonServers")
                    if isinstance(off, list):
                        disabled = frozenset(str(n) for n in off)
                    add_map(f"{c} (local scope, project {key})",
                            pcfg.get("mcpServers"), root)
                root = real(root)
                claude_projects[root] = claude_projects.get(root, frozenset()) | disabled

    codex_home = os.environ.get("CODEX_HOME")
    codex = (as_path(codex_home) if codex_home else Path.home() / ".codex")
    if codex is not None:
        data = load(codex / "config.toml")
        if isinstance(data, dict):
            add_map(str(codex / "config.toml"), data.get("mcp_servers"), None)
            trusted = data.get("projects")
            if isinstance(trusted, dict):
                for key, tcfg in trusted.items():
                    root = as_path(key)
                    if (root is not None and isinstance(tcfg, dict)
                            and tcfg.get("trust_level") == "trusted"):
                        codex_trusted.add(real(root))

    if vault is not None:
        claude_projects.setdefault(real(vault), frozenset())

    def settings_disabled(settings_dir: Path) -> frozenset:
        names: set[str] = set()
        for f in (settings_dir / "settings.json",
                  settings_dir / "settings.local.json"):
            data = load(f, count=False)
            off = data.get("disabledMcpjsonServers") if isinstance(data, dict) else None
            if isinstance(off, list):
                names |= {str(n) for n in off}
        return frozenset(names)

    claude_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    user_settings = (as_path(claude_dir) if claude_dir else None) or (
        Path.home() / ".claude")
    user_disabled = settings_disabled(user_settings)
    for root, disabled in claude_projects.items():
        disabled = disabled | user_disabled | settings_disabled(root / ".claude")
        for folder in (root, *root.parents):
            f = folder / ".mcp.json"
            data = load(f)
            if isinstance(data, dict):
                add_map(str(f), data.get("mcpServers"), root, disabled)
        f = root / ".cursor" / "mcp.json"
        data = load(f)
        if isinstance(data, dict):
            add_map(str(f), data.get("mcpServers"), root)
    for root in codex_trusted:
        f = root / ".codex" / "config.toml"
        data = load(f)
        if isinstance(data, dict):
            add_map(str(f), data.get("mcp_servers"), root)
    n_read = sum(1 for k, v in parsed.items() if v is not None and k in counted)
    return servers, n_read, unreadable


def _getenv(name: str) -> Optional[str]:
    """A non-empty environment variable, or None; a name that cannot be an
    environment variable (a NUL or a lone surrogate) is None too."""
    try:
        return os.environ.get(name) or None
    except (ValueError, UnicodeError):
        return None


# ${VAR}, ${VAR:-default}, ${env:VAR} (Cursor), ${userHome},
# ${workspaceFolder} and ${workspaceFolderBasename} (Cursor),
# ${CLAUDE_PROJECT_DIR} (Claude Code). The body excludes `$` and braces so
# a run of unclosed `${` costs linear time.
_MCP_VAR = re.compile(r"\$\{([^{}$]*)\}")
# Unbraced $VAR, which only a shell expands.
_SHELL_VAR = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)")
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish"})


# OpenCode substitutes in two passes over each string of the config text
# (packages/core/src/config/variable.ts in the OpenCode source): first
# `{env:NAME}` (the name is everything up to the next `}`; an unset variable
# becomes an empty string), then `{file:path}` over that result. `$NAME` is
# not touched.
_OPENCODE_ENV = re.compile(r"\{env:([^}]+)\}")
_OPENCODE_FILE = re.compile(r"\{file:[^}]+\}")


def _expand_opencode_vars(s: str) -> tuple[str, list[str], list[str]]:
    """`s` with OpenCode's `{env:NAME}` replaced from doctor's environment,
    the `{env:}` names it could not expand, and the `{file:...}` references
    left in the result (including ones an `{env:}` value or expansion
    produced). OpenCode turns an unset variable into an empty string, but its
    environment may differ from doctor's, so an unset one is left in place
    and reported rather than guessed to be empty, which could hide a path.
    The content of a `{file:...}` reference is not read."""
    missing: list[str] = []

    def sub(m: "re.Match[str]") -> str:
        value = _getenv(m.group(1))
        if value is not None:
            return value
        missing.append(f"env:{m.group(1)}")
        return m.group(0)

    text = _OPENCODE_ENV.sub(sub, s)
    return text, missing, _OPENCODE_FILE.findall(text)


def _expand_shell_script(text: str, child_env: Optional[dict]) -> str:
    """Expand simple shell parameters, honoring quoting and the child's environment."""
    quoted = ""
    pos = 0
    parts = []
    while pos < len(text):
        char = text[pos]
        if char == "\\" and quoted != "'":
            parts.append(text[pos:pos + 2])
            pos += 2
            continue
        if char in ("'", '"') and (not quoted or quoted == char):
            quoted = "" if quoted else char
        if char == "$" and quoted != "'":
            match = _SHELL_VAR.match(text, pos) or _MCP_VAR.match(text, pos)
            if match and _ENV_NAME.fullmatch(match[1]):
                value = (child_env or {}).get(match[1], _getenv(match[1]))
                if isinstance(value, str):
                    parts.append(value)
                    pos = match.end()
                    continue
        parts.append(char)
        pos += 1
    return "".join(parts)


def _expand_mcp_vars(s: str, project: Optional[Path], shell: bool = False,
                     local: Optional[dict] = None) -> tuple[str, list[str]]:
    """`s` with the variables MCP clients expand replaced, and the braced
    names it could not expand (an unbraced one is reported as `$`, since
    its "name" may be the tail of a secret). `shell` also expands unbraced
    `$VAR`, for the script of a shell command. Environment variables come
    from doctor's environment, which may differ from the client's, and
    otherwise from the server's own `local` env block (a placeholder the
    server fills itself). A value taken from `local` is expanded once more,
    so the pass-through form `NAME: ${NAME}` does not stand for itself."""
    missing: list[str] = []

    def env(name: str) -> Optional[str]:
        value = _getenv(name)
        if value is not None:
            return value
        value = local.get(name) if isinstance(local, dict) else None
        if not isinstance(value, str) or not value:
            return None
        if "$" in value:
            value, inner = _expand_mcp_vars(value, project, shell=shell)
            if inner:
                return None
        return value

    def braced(m: "re.Match[str]") -> str:
        name = m.group(1)
        if name == "userHome":
            return str(Path.home())
        if name in ("workspaceFolder", "CLAUDE_PROJECT_DIR"):
            if project is not None:
                return str(project)
            missing.append(name)
            return m.group(0)
        if name == "workspaceFolderBasename":
            return project.name if project is not None else ""
        if name == "pathSeparator":
            return "/"
        if name.startswith("env:"):
            name = name[4:]
        default = None
        if ":-" in name:
            name, default = name.split(":-", 1)
        value = env(name)
        if value is not None:
            return value
        if default is not None:
            return default
        missing.append(name)
        return m.group(0)

    def unbraced(m: "re.Match[str]") -> str:
        value = env(m.group(1))
        if value is None:
            missing.append("$")
            return m.group(0)
        return value

    s = _MCP_VAR.sub(braced, s)
    if shell:
        s = _SHELL_VAR.sub(unbraced, s)
    return s, missing


# A string is also checked piece by piece, split at = , : ; and,
# separately, at whitespace, so `--root=<p>`, `src=<p>,dst=..`,
# `-v <p>:/data`, `a,<p>` and `sh -c "cat <p>"` are all seen, and a path
# with a space still is in the first split.
_MCP_PATH_SPLIT = re.compile(r"[=,:;]+")
_MCP_WORD_SPLIT = re.compile(r"\s+")
# Longer than any real path list; beyond this a value is reported, not
# scanned.
_MCP_VALUE_MAX = 16384


class _ScanBudget:
    """How many more path candidates the check may resolve. Each resolve
    costs file-system calls, so a config made of huge values is reported
    instead of scanned for minutes."""

    def __init__(self, left: int = 20000) -> None:
        self.left = left
        # A path resolves the same for every project that sees it (an
        # ancestor .mcp.json is read once per project below it), so only
        # new paths cost budget.
        self.resolved: dict[Path, Path] = {}
        self.existing: dict[Path, bool] = {}

    def exists(self, candidate: Path) -> bool:
        if candidate not in self.existing:
            if self.left <= 0:
                raise _ScanBudgetExceeded
            self.left -= 1
            self.existing[candidate] = candidate.exists()
        return self.existing[candidate]

    def resolve(self, candidate: Path) -> Path:
        if candidate not in self.resolved:
            if self.left <= 0:
                raise _ScanBudgetExceeded
            self.left -= 1
            self.resolved[candidate] = candidate.resolve()
        return self.resolved[candidate]


class _ScanBudgetExceeded(Exception):
    pass


_FILE_URL = re.compile(r"file://([^\s'\"]+)")


def _paths_named(s: str, base: Optional[Path], budget: _ScanBudget,
                 positional: bool = False) -> tuple[list[Path], bool]:
    """Resolved paths that `s` names, and whether it holds a `./`-style
    relative path with no `base` to resolve it against.

    The string is checked whole, split at = , : ;, split into shell words
    (so a quoted path with a space stays one word), and with the
    percent-escapes of each `file://` URL decoded. A piece counts as a path
    when it is absolute or starts with `~` (a lone `/` too: as
    `--root=/` it grants everything), or when it is `.`, `..`, `./x` or
    `../x`. A relative path such as `notes/x` counts when it exists under
    `base`; a bare name such as `notes` only when it is also a `positional`
    argument, never as an option's value, which is mostly a word
    (`--scope shared`).
    """
    from urllib.parse import unquote
    words: list[str] = []
    try:
        words = shlex.split(s)
    except ValueError:
        pass
    pieces = [s, *_MCP_PATH_SPLIT.split(s), *_MCP_WORD_SPLIT.split(s), *words]
    for w in words:
        pieces += _MCP_PATH_SPLIT.split(w)
    pieces += [unquote(m.group(1)) for m in _FILE_URL.finditer(s)]
    found: list[Path] = []
    unresolvable = False
    for i, piece in enumerate(dict.fromkeys(pieces)):
        piece = piece.strip().strip("'\"")
        if not piece:
            continue
        try:
            p = os.path.expanduser(piece)
            if os.path.isabs(p):
                candidate = Path(p)
            elif piece in (".", "..") or piece.startswith(("./", "../")):
                if base is None:
                    unresolvable = True
                    continue
                candidate = base / piece
            elif (base is not None and (positional and i == 0 or "/" in piece)
                    and not piece.startswith(("-", "@")) and "://" not in piece
                    and budget.exists(base / piece)):
                candidate = base / piece
            else:
                continue
            found.append(budget.resolve(candidate))
        except (OSError, RuntimeError, ValueError):
            # A NUL, or a `~user` that does not exist: no program can open
            # this path either.
            continue
    return found, unresolvable


def _reaches(p: Path, vaults: list[Path], fold: bool = False) -> bool:
    """`p` is a vault, inside one, or a folder that contains one. With
    `fold` (macOS), parts compare case-insensitively."""
    if fold:
        pp = [x.casefold() for x in p.parts]
        for v in vaults:
            vp = [x.casefold() for x in v.parts]
            n = min(len(pp), len(vp))
            if pp[:n] == vp[:n]:
                return True
        return False
    return any(p == v or v in p.parents or p in v.parents for v in vaults)


def _inside(p: Path, vaults: list[Path], fold: bool = False) -> bool:
    """`p` is a vault or inside one."""
    if fold:
        pp = [x.casefold() for x in p.parts]
        return any(pp[:len(v.parts)] == [x.casefold() for x in v.parts]
                   for v in vaults)
    return any(p == v or v in p.parents for v in vaults)


# Every process inherits these from its parent, so a value that names the
# home folder or / gives a server nothing it would not have anyway; they
# count only when they point at the vault or into it.
_INHERITED_ENV = frozenset({
    "HOME", "USERPROFILE", "PWD", "OLDPWD", "TMPDIR", "TMP", "TEMP", "PATH",
    "SHELL",
})
# Env keys whose value is likely a path, for which an unexpandable variable
# is worth a WARN. Others (`GITHUB_TOKEN: ${GITHUB_TOKEN}`) are mostly
# secrets passed through, which the check does not need.
_ENV_NAME = re.compile(r"(env:)?[A-Za-z_][A-Za-z0-9_]{0,63}")
_PATHLIKE_ENV_KEY = re.compile(r"DIR|PATH|ROOT|FOLDER|HOME|FILE|VAULT|MOUNT",
                               re.IGNORECASE)


def _printable(s: str) -> str:
    """`s` with control characters and lone surrogates escaped, so a name
    from a config file can neither break printing nor rewrite the terminal."""
    return "".join(
        c if c.isprintable() and not 0xD800 <= ord(c) <= 0xDFFF
        else f"\\x{ord(c):02x}" if ord(c) < 0x100 else f"\\u{ord(c):04x}"
        for c in s)


# Per-machine, under the untracked .schist/ runtime dir: the servers a
# client starts are set up machine by machine, and any spoke can edit this
# file without touching a hub-tracked one.
VAULT_ACCESS_RELPATH = (".schist", "vault-access.yaml")
_VAULT_ACCESS_FILE = "/".join(VAULT_ACCESS_RELPATH)


def _allowed_mcp_servers(vault: Path) -> tuple[set[str], list[str]]:
    """Server names listed under `allowed_mcp_servers` in the vault's
    .schist/vault-access.yaml, and problems with that list. A missing file
    allows nothing and is not a problem; an unreadable or malformed one
    allows nothing and is reported. A non-string entry (`on`, `007`, which
    YAML reads as a boolean and a number) is left out and reported."""
    path = vault.joinpath(*VAULT_ACCESS_RELPATH)
    problem = (f"{_VAULT_ACCESS_FILE} must be a mapping with a list "
               "`allowed_mcp_servers`")
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return set(), []
    except (OSError, UnicodeDecodeError):
        return set(), [f"{_VAULT_ACCESS_FILE} cannot be read"]
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError:
        return set(), [problem]
    if raw is None:
        return set(), []
    if not isinstance(raw, dict):
        return set(), [problem]
    names = raw.get("allowed_mcp_servers")
    if not isinstance(names, list):
        return set(), [problem]
    allowed = {n for n in names if isinstance(n, str)}
    if any(not isinstance(n, str) for n in names):
        return allowed, [f"{_VAULT_ACCESS_FILE} `allowed_mcp_servers` has "
                         "entries that are not strings; quote names such as "
                         "'on' or '007'"]
    return allowed, []


def check_vault_access(vault_path: Optional[str]) -> CheckResult:
    """FAIL when an MCP server other than schist can read the vault.

    A server whose command, args or env values name the vault, a folder
    inside it, or a folder that contains it (a filesystem server rooted at
    `~`) reads notes without schist's scope and ACL checks. Strings are
    checked whole and piece by piece, after expanding the variables MCP
    clients expand; relative paths resolve against the entry's `cwd` or the
    project it belongs to. The folder a server is started in (its `cwd`, or
    the project) does not count by itself, since clients start every server
    in the project folder. schist's own entry is recognized by what it runs
    (_is_schist_server).

    Offenders are listed by config file, server name and field, never by
    value, since env values can hold tokens. What the check cannot decide
    (a config file it cannot parse, a variable it cannot expand, a relative
    path with no known start folder, a malformed allowlist) makes it WARN.
    Servers reached by URL have no local paths to check, so the PASS message
    names them. Servers listed under `allowed_mcp_servers` in the vault's
    .schist/vault-access.yaml (per machine, untracked) are reported in the
    PASS message instead.
    """
    label = "Vault access"
    if not vault_path:
        return CheckResult("SKIP", label, "skipped (no vault)")
    try:
        given = Path(os.path.expanduser(vault_path)).absolute()
        if not given.is_dir():
            return CheckResult("SKIP", label, "skipped (vault does not exist)")
        vaults = [given.resolve()]
    except (OSError, RuntimeError, ValueError):
        return CheckResult("SKIP", label, "skipped (vault path unresolvable)")
    fold = sys.platform == "darwin"
    allowed, allow_problems = _allowed_mcp_servers(given)
    servers, n_read, unreadable = _all_mcp_servers(vault_path)

    offenders: list[str] = []
    unsure: list[str] = []
    allowed_hits: list[str] = []
    url_only: list[str] = []
    budget = _ScanBudget()
    too_much: Optional[str] = None
    for s in servers:
        cfg = s.cfg
        if _is_schist_server(s.name, cfg):
            continue
        fields: list[str] = []
        doubts: list[str] = []
        command = cfg.get("command")
        own_env = cfg.get("env") if isinstance(cfg.get("env"), dict) else None
        shell = isinstance(command, str) and _runner_name(command) in _SHELLS

        def scan(field: str, items: list[tuple[str, Any]],
                 start: Optional[Path], oc: bool = False) -> None:
            hit = False
            prev: Any = None
            for key, v in items:
                is_positional = (field == "args" and not (
                    isinstance(prev, str) and prev.startswith("-")
                    and "=" not in prev and prev != "--"))
                previous, prev = prev, v
                if not isinstance(v, str):
                    continue
                if len(v) > _MCP_VALUE_MAX:
                    doubts.append(f"{field}: value too long to check")
                    continue
                try:
                    if oc:
                        text, missing, files = _expand_opencode_vars(v)
                        if files:
                            doubts.append(f"{field}: cannot read a "
                                          "{file:...} reference")
                        # Only the shell's script argument expands dollar variables.
                        script = (shell and field == "args" and isinstance(previous, str)
                                  and re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", previous))
                        if script:
                            text = _expand_shell_script(text, own_env)
                        # A non-shell child can implement its own expansion. Its
                        # hypothetical path is tested separately from actual text.
                        possible, more = _expand_mcp_vars(text, s.project, shell=True, local=own_env)
                        missing += more
                        if possible != text:
                            candidates, _ = _paths_named(possible, start, budget, positional=is_positional)
                            if any(_reaches(p, vaults, fold) for p in candidates):
                                doubts.append(f"{field}: child variable expansion could reach the vault")
                    else:
                        text, missing = _expand_mcp_vars(
                            v, s.project, shell=shell and field == "args",
                            local=own_env)
                    if missing and (oc or field != "env"
                                    or _PATHLIKE_ENV_KEY.search(key)):
                        names = [f"${{{n}}}" if _ENV_NAME.fullmatch(n)
                                 else "a variable" for n in missing if n != "$"]
                        if "$" in missing:
                            names.append("a shell variable")
                        doubts.append(f"{field}: cannot expand "
                                      + ", ".join(dict.fromkeys(names)))
                    paths, unresolvable = _paths_named(
                        text, start, budget, positional=is_positional)
                except _ScanBudgetExceeded:
                    raise
                except (OSError, RuntimeError, ValueError, UnicodeError):
                    doubts.append(f"{field}: value cannot be checked")
                    continue
                if unresolvable:
                    doubts.append(f"{field}: relative path with no known "
                                  "start folder")
                if field in ("env", "env_vars") and key in _INHERITED_ENV:
                    hit = hit or any(_inside(p, vaults, fold) for p in paths)
                else:
                    hit = hit or any(_reaches(p, vaults, fold) for p in paths)
            if hit:
                fields.append(field)

        cwd = cfg.get("cwd")

        def start_folder(oc: bool) -> Optional[Path]:
            base = s.project
            if isinstance(cwd, str):
                try:
                    if oc:
                        text, missing, files = _expand_opencode_vars(cwd)
                        missing += files
                        if missing or "$" in text:
                            doubts.append("cwd: start folder depends on a variable or file reference")
                    else:
                        text, missing = _expand_mcp_vars(cwd, s.project)
                    text = os.path.expanduser(text)
                    if missing:
                        base = None
                    elif os.path.isabs(text):
                        base = Path(text)
                    elif s.project is not None:
                        base = s.project / text
                    else:
                        base = None
                except (RuntimeError, ValueError, UnicodeError):
                    base = None
            return base

        try:
            oc = s.opencode
            base = start_folder(oc)
            scan("command", [("", command)], base, oc)
            args = cfg.get("args")
            scan("args", [("", a) for a in args]
                 if isinstance(args, list) else [], base, oc)
            if own_env is not None:
                scan("env", [(str(k), v) for k, v in own_env.items()],
                     base, oc)
            forwarded = cfg.get("env_vars")
            if isinstance(forwarded, list):
                # Codex passes these through from its own environment.
                scan("env_vars", [(str(n), _getenv(n)) for n in forwarded
                                  if isinstance(n, str)], base, oc)
        except _ScanBudgetExceeded:
            too_much = f"{_printable(s.where)}: {_printable(s.name)}"
            break
        if not isinstance(command, str) and isinstance(cfg.get("url"), str):
            url_only.append(_printable(s.name))

        entry = f"{_printable(s.where)}: {_printable(s.name)}"
        if s.name in allowed:
            if fields or doubts:
                allowed_hits.append(entry)
            continue
        if fields:
            offenders.append(
                f"{entry} ({', '.join(dict.fromkeys(fields))})")
        unsure += [f"{entry} ({d})" for d in dict.fromkeys(doubts)]

    offenders = list(dict.fromkeys(offenders))
    unsure = list(dict.fromkeys(unsure))
    unparsed = list(unreadable)
    limits = ([f"the MCP configs hold more path-like values than doctor "
               f"checks; it stopped at {too_much} and did not check the "
               f"servers after it"] if too_much else [])
    unchecked = unparsed + limits + unsure + allow_problems
    also = f"; also could not check: {'; '.join(unchecked)}" if unchecked else ""
    if offenders:
        return CheckResult(
            "FAIL", label,
            "MCP servers other than schist can read the vault, bypassing its "
            "scope and ACL checks: " + "; ".join(offenders) + also,
            "Remove the vault path, or a folder that contains it such as ~, "
            "from those servers, or turn them off (Claude Code: "
            "`disabledMcpjsonServers` for a project's .mcp.json servers; "
            "Codex: `enabled = false`; OpenCode: `\"disabled\": true`). If one of them should read the "
            "vault, add its name to `allowed_mcp_servers` in "
            f"{_VAULT_ACCESS_FILE} in the vault. The file is per machine "
            "and not synced: list the server on each machine where it "
            "should read the vault.",
        )
    if unchecked:
        fixes = []
        if any(u.endswith("(cannot be parsed)") for u in unparsed):
            fixes.append("fix the config files that cannot be parsed")
        if any(u.endswith("(too large to check)") for u in unparsed):
            fixes.append("check the servers in the files too large to check "
                         "by hand")
        if limits:
            fixes.append("check the servers doctor did not reach by hand")
        if unsure:
            fixes.append("make sure each server named does not reach the "
                         "vault (set the variable in the shell that runs "
                         "`schist doctor`, or give the path in full); a "
                         "server that should read the vault can be added to "
                         f"`allowed_mcp_servers` in {_VAULT_ACCESS_FILE}")
        if allow_problems:
            fixes.append(f"fix the allowlist in {_VAULT_ACCESS_FILE}")
        fix = "; ".join(fixes)
        return CheckResult(
            "WARN", label,
            "could not check every MCP server for vault access: "
            + "; ".join(unchecked),
            fix[0].upper() + fix[1:] + ".",
        )
    if allowed_hits:
        parts = [f"no MCP server other than schist and the allowed ones names "
                 f"the vault by path ({n_read} config file(s) read)",
                 f"allowed in {_VAULT_ACCESS_FILE}: "
                 + "; ".join(allowed_hits)]
    else:
        parts = [f"no MCP server other than schist names the vault by path "
                 f"({n_read} config file(s) read)"]
    if url_only:
        parts.append("reached by URL, not checked: "
                     + ", ".join(dict.fromkeys(url_only)))
    return CheckResult("PASS", label, "; ".join(parts))


def check_mcp_config(vault_path: Optional[str]) -> CheckResult:
    """Check if schist is configured in any known MCP client config.

    Covers every path in _mcp_config_candidates — Claude Code, Claude Desktop,
    project-scoped settings, Claude Science, Cursor — and both registry shapes,
    via the shared parser.

    Beyond locating the entry, validates (issue #43):
      1. args[0] exists on disk (REQUIRED)
      2. env.SCHIST_VAULT_PATH matches vault_path if provided
      3. args[0] matches the auto-detected current mcp-server path
    """
    # ENTRY PARSING is shared with check_mcp_cli_spawn and
    # check_memory_db_path, not just the file list (#569). #561 shared
    # _mcp_config_candidates and claimed to have shared the parsing; it had
    # not, so this check still understood only `{"mcpServers": {...}}` and
    # skipped Claude Science's `{"servers": [...]}` registry entirely. A user
    # whose only client is Claude Science then got two checks contradicting
    # each other in one run: `MCP CLI spawn` PASS naming the entry, and this
    # one WARNing "no schist entry found". Sharing the parser is what makes
    # that impossible rather than merely unlikely.
    #
    # include_malformed: a present-but-null schist entry must report as
    # malformed, not as absent (#441).
    entries = _discover_mcp_schist_entries(vault_path, include_malformed=True)
    located = entries[0] if entries else None

    if not located:
        return CheckResult(
            "WARN", "MCP", "no schist entry found",
            "Run `schist init --print-mcp-config --identity <name>` and "
            "execute the printed `claude mcp add` command.",
        )

    config_path, entry_name, entry = located
    # The schist-key branches above intentionally accept a present-but-null (or
    # otherwise non-dict) entry so this single point reports it as a WARN rather
    # than crashing on `.get()` (#441). Reachable via `{"mcpServers":{"schist":
    # null}}` in any candidate file, including the Cursor fallback.
    if not isinstance(entry, dict):
        return CheckResult(
            "WARN", "MCP", f"schist entry in {config_path} is not a JSON object",
            "Re-run `schist init --print-mcp-config --identity <name>` and "
            "replace the malformed schist entry in your Claude Code config.",
        )
    # A well-formed dict entry can still carry a non-list `args` (null, scalar,
    # dict) — subscripting args[0] would raise and crash the unshielded doctor
    # run (#441 class). Normalize to [] so it degrades to the "no args[0]" WARN.
    args = entry.get("args")
    if not isinstance(args, list):
        args = []
    args0 = str(args[0]) if args else ""

    warnings: list[str] = []

    # Sub-check 1 (required): args[0] is_file
    if not args0:
        warnings.append("MCP entry has no args[0]")
    elif not Path(args0).is_file():
        warnings.append(f"MCP entry points at {args0} which does not exist")

    # Sub-check 2: env SCHIST_VAULT_PATH matches current vault
    if vault_path and args0:
        env = entry.get("env")
        if not isinstance(env, dict):  # truthy non-dict env survives `or {}` — #441 class
            env = {}
        entry_vault = env.get("SCHIST_VAULT_PATH", "")
        if entry_vault and Path(entry_vault).resolve() != Path(vault_path).resolve():
            warnings.append(
                f"MCP env SCHIST_VAULT_PATH={entry_vault} ≠ current vault {vault_path}"
            )

    # Sub-check 3: args[0] matches auto-detected mcp-server/dist/index.js
    if args0 and Path(args0).is_file():
        detected = _auto_detect_mcp_path()
        if detected and Path(detected).resolve() != Path(args0).resolve():
            warnings.append(
                f"MCP entry's dist/index.js path differs from auto-detected current path"
            )

    if warnings:
        return CheckResult(
            "WARN", "MCP", "; ".join(warnings),
            "Re-run `schist init --print-mcp-config --identity <name>` and "
            "update the entry in your Claude Code config.",
        )

    return CheckResult(
        "PASS", "MCP", f"{entry_name} in {config_path} (args[0]={args0})",
    )


# Match `REQUIRED_DOCS_COLUMNS = new Set([ "id", "title", ... ])` in the
# compiled JS. Tolerant of newlines and trailing commas. The inner-string
# match is non-greedy so a later `Set(...)` literal in the file doesn't
# extend the capture. The optional `(?::[^=]*)?` also tolerates the source
# form's type annotation (`: ReadonlySet<string>`), so
# cli/tests/test_index_contract.py can pin this regex against the REAL
# sqlite-reader.ts text — a refactor of the literal there would otherwise
# silently downgrade this check to SKIP on the next build.
_REQUIRED_DOCS_RE = re.compile(
    r"REQUIRED_DOCS_COLUMNS(?::[^=]*)?\s*=\s*new\s+Set\(\s*\[(.*?)\]\s*\)",
    re.DOTALL,
)
# Same shape for the `concepts` table (#494). The source form carries a
# type annotation, which the optional colon arm tolerates.
_REQUIRED_CONCEPTS_RE = re.compile(
    r"REQUIRED_CONCEPTS_COLUMNS(?::[^=]*)?\s*=\s*new\s+Set\(\s*\[(.*?)\]\s*\)",
    re.DOTALL,
)
_DOC_COL_STRING_RE = re.compile(r"""['"]([a-zA-Z_][a-zA-Z0-9_]*)['"]""")

# Tool definitions in the compiled tool-registry.js are object literals whose
# first property is `name: "..."`. Requiring the preceding `{` scopes the match
# to those literals so a `name: "x"` that appears inside a description string or
# a comment (tsc keeps comments) can't be harvested as a phantom live tool —
# which would silently mask a stale skill reference (false negative).
_MCP_TOOL_NAME_RE = re.compile(r'\{\s*name:\s*"([a-z][a-z0-9_]*)"')
# Keys of the REMOVED_TOOLS tombstone map, to tell "retired" apart from "typo".
# Bound the block at the closing brace on its own line (`\n}`): a `}` inside a
# tombstone message string sits within quotes mid-line, never line-leading, so
# this won't truncate early and drop later keys. A regex can't balance braces;
# this matches the shape `tsc` emits and degrades to an empty set otherwise.
_MCP_REMOVED_BLOCK_RE = re.compile(
    r"REMOVED_TOOLS\s*=\s*\{(.*?)\n\s*\}", re.DOTALL
)
# Match only line-leading keys (`  toolname:`). Object keys sit at the start of
# their line; a `word:` inside a tombstone message string (e.g. "unlock step:")
# falls on a continuation line that starts with a quote, so MULTILINE-anchoring
# to ^ keeps prose colons from being misread as removed-tool names.
_MCP_REMOVED_KEY_RE = re.compile(r"^\s*([a-z][a-z0-9_]*)\s*:", re.MULTILINE)
# How skills reference a schist tool: the `mcp__schist__<tool>` prefix form,
# used in both `allowed-tools:` frontmatter and inline prose.
_SKILL_TOOL_REF_RE = re.compile(r"mcp__schist__([a-z][a-z0-9_]*)")


def _mcp_dist_dir_from_config(vault_path: Optional[str]) -> Optional[Path]:
    """Return the dist/ directory of the configured MCP entry, or None.

    Mirrors `check_mcp_config`'s lookup order so doctor reports against the
    actual deployed dist (not just the source checkout's local build).
    """
    for entry in _mcp_config_entries(vault_path):
        args = entry.get("args")
        if not isinstance(args, list) or not args:
            continue
        args0 = Path(str(args[0]))
        if args0.is_file():
            return args0.parent
    return None


def _mcp_config_entry(vault_path: Optional[str]) -> Optional[dict]:
    """The configured schist MCP server entry ({"command", "args", ...}) of
    the first config file that has one, or None."""
    return next(_mcp_config_entries(vault_path), None)


def _mcp_config_entries(vault_path: Optional[str]):
    """Each config file's schist MCP server entry, in `check_mcp_config`'s
    order."""
    candidates = [
        Path.home() / ".claude.json",
        Path.home() / ".claude" / "settings.json",
        Path.home() / ".claude" / "settings.local.json",
    ]
    if vault_path:
        candidates.append(Path(vault_path) / ".claude" / "settings.json")
        candidates.append(Path(vault_path) / ".claude" / "settings.local.json")
    candidates.append(Path.home() / ".cursor" / "mcp.json")
    opencode = _opencode_config_path()
    candidates.append(opencode)

    for c in candidates:
        if not c.exists():
            continue
        try:
            data = _read_client_json(c)
        except Exception:
            continue
        # Same non-dict/null-shape hardening as check_mcp_config (#437, #441):
        # this helper feeds the schema/vocab-alignment checks, which also run
        # under run_doctor's unshielded loop.
        if not isinstance(data, dict):
            continue
        if c == opencode:
            servers = {
                k: _normalize_mcp_entry(v)
                for k, v in _opencode_server_block(data.get("mcp")).items()
                if isinstance(v, dict) and not _opencode_not_started(v)
            }
        else:
            servers = data.get("mcpServers")
        if not isinstance(servers, dict):
            continue
        entry = servers.get("schist")
        # Fall through to the args scan when the schist entry is absent, null,
        # non-dict, OR an empty dict — preserving the original falsy semantics
        # while the isinstance half guards the #441 non-dict crash.
        if not isinstance(entry, dict) or not entry:
            entry = None
            for cfg in servers.values():
                if not isinstance(cfg, dict):
                    continue
                args = cfg.get("args")
                if not isinstance(args, list):
                    continue  # null/scalar args is not iterable — #441 crash class
                if any("schist" in str(a) or "dist/index.js" in str(a) for a in args):
                    entry = cfg
                    break
        if not entry:
            continue
        yield entry


# node options that take the next argument as their value, so it is not
# the script: `node -r dotenv/config dist/index.js`.
_NODE_VALUE_OPTIONS = frozenset({
    "-r", "--require", "--import", "--loader", "--experimental-loader",
    "--env-file", "--env-file-if-exists", "--input-type", "--conditions", "-C",
    "--title", "--disable-warning", "--watch-path", "--inspect-port",
    "--openssl-config", "--redirect-warnings",
    # Listed by `node --help` as taking a value (`--opt=...`).
    "--allow-fs-read", "--allow-fs-write", "--build-snapshot-config",
    "--cpu-prof-dir", "--cpu-prof-interval", "--cpu-prof-name",
    "--diagnostic-dir", "--disable-proto", "--dns-result-order",
    "--experimental-config-file", "--experimental-default-type",
    "--experimental-sea-config", "--heap-prof-dir", "--heap-prof-interval",
    "--heap-prof-name", "--heapsnapshot-near-heap-limit",
    "--heapsnapshot-signal", "--icu-data-dir", "--inspect-publish-uid",
    "--localstorage-file", "--max-http-header-size", "--report-dir",
    "--report-directory", "--report-filename", "--report-signal",
    "--secure-heap", "--secure-heap-min", "--snapshot-blob",
    "--tls-cipher-list", "--tls-keylog", "--trace-event-categories",
    "--trace-event-file-pattern", "--unhandled-rejections", "--use-largepages",
    "--v8-pool-size",
})

# node options after which node does not run the script argument: it
# evaluates inline code, runs a package.json script, runs its test runner,
# checks syntax, or opens a REPL. Any positional file is then not the server.
_NODE_NO_SCRIPT_OPTIONS = frozenset({
    "-e", "--eval", "-p", "--print", "-pe", "-ep", "--run", "--test",
    "-c", "--check", "-i", "--interactive",
})


def _unwrap_env(command: str, args: list) -> tuple[str, list]:
    """The command and args an `env` wrapper runs: `env [-i] [-u NAME]
    [NAME=VALUE ...] node dist/index.js` runs `node dist/index.js`. Any other
    command is returned unchanged. `env -S` (one string to split) is not
    split, so its entry finds no server."""
    if _runner_name(command) != "env":
        return command, args
    rest = [str(a) for a in args]
    while rest:
        a = rest[0]
        if a in ("-S", "--split-string") or a.startswith("--split-string="):
            return "", []
        if a in ("-u", "--unset", "-C", "--chdir"):
            rest = rest[2:]
        elif a.startswith("-") or "=" in a:
            rest = rest[1:]
        else:
            return a, rest[1:]
    return "", []


def _runner_packages(args: list) -> tuple[list[str], list[str]]:
    """The packages an npx-style runner is told to run (`-p`/`--package`
    values) and its positional arguments, as _schist_evidence reads them."""
    packages: list[str] = []
    positional: list[str] = []
    it = iter(str(a) for a in args)
    for a in it:
        if a in ("-p", "--package"):
            packages.append(next(it, ""))
        elif a.startswith("--package="):
            packages.append(a.split("=", 1)[1])
        elif a in _NPX_VALUE_OPTIONS:
            next(it, None)
        elif not a.startswith("-"):
            positional.append(a)
    return packages, positional


def _npx_pinned_version(args: list) -> Optional[str]:
    """The version an npx-style entry pins for @schist/mcp-server
    (`@schist/mcp-server@0.3.0`, as the package run or a `--package` value),
    or None when it pins none."""
    packages, positional = _runner_packages(args)
    for spec in packages or positional[:1]:
        m = _SCHIST_NPM_SPEC.fullmatch(spec)
        if m and m.group(1):
            return m.group(1)[1:]
    return None


def _package_version(dist_dir: Path) -> Optional[str]:
    """The version in the package.json beside `dist_dir`, or None."""
    try:
        data = json.loads((dist_dir.parent / "package.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    version = data.get("version") if isinstance(data, dict) else None
    return version if isinstance(version, str) else None


def _node_script(args: list, runner: str = "node") -> Optional[str]:
    """The script a node-style runner runs: the first argument that is
    neither an option nor the value of one. Options are read only up to
    that argument (what follows is the script's own arguments), except
    that when it is not an existing file (`bun run x.ts`, `tsx watch
    x.ts`; only for bun and tsx, whose first argument may be a
    subcommand) the first later argument with a script suffix is taken. For
    node the first argument is the script, so a missing one stays missing. Long
    option names are compared with `_` read as `-`, as node does. None
    when an option makes node run something other than a file (`-e`,
    `-p`, `--run`, `--test`, ...), since then no argument is the server."""
    args = [str(a) for a in args]
    skip_value = False
    options_done = False
    first = None
    later: list[str] = []
    for a in args:
        if first is not None:
            later.append(a)
            continue
        if skip_value:
            skip_value = False
            continue
        if a == "--":
            options_done = True
            continue
        if not options_done and a.startswith("-"):
            name, eq, val = a.partition("=")
            if name.startswith("--"):
                name = name.replace("_", "-")
            if name in _NODE_NO_SCRIPT_OPTIONS:
                return None
            skip_value = not eq and name in _NODE_VALUE_OPTIONS
            continue
        first = a
    if first is None:
        return None
    try:
        if Path(first).expanduser().is_file():
            return first
    except (OSError, ValueError):
        return first
    if runner not in ("bun", "tsx"):
        return first
    return next((a for a in later if a.endswith(_SCRIPT_SUFFIXES)), first)


def _mcp_server_dist_dir(entry: dict) -> Optional[Path]:
    """The dist/ directory of the server `entry` starts, or None when it
    cannot be found. Follows symlinks: `node <link>` where the link points
    into dist/, and a bare command (a bin link on PATH, found with
    shutil.which and resolved). An `env` wrapper is unwrapped. An npx-style
    runner of a package is not found (it runs from the runner's own cache),
    and neither is a command whose target has no markdown-parser.js near it."""
    cwd = entry.get("cwd") if isinstance(entry.get("cwd"), str) and entry.get("cwd") else None

    def dist_of(path: Path) -> Optional[Path]:
        try:
            path = path.expanduser()
            if not path.is_absolute():
                # A relative path is read from the client's directory, which
                # doctor knows only from the entry's `cwd` field.
                if cwd is None:
                    return None
                path = Path(cwd).expanduser() / path
            real = path.resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            # ValueError: a path with a NUL byte, from a hand-edited config.
            return None
        if not real.is_file():
            return None
        for d in (real.parent, real.parent.parent, real.parent.parent.parent):
            if (d / "markdown-parser.js").is_file():
                return d
            if (d / "dist" / "markdown-parser.js").is_file():
                return d / "dist"
        return None

    command = str(entry.get("command") or "")
    args = entry.get("args") if isinstance(entry.get("args"), list) else []
    command, args = _unwrap_env(command, args)
    runner = _runner_name(command)
    if runner in _NODE_RUNNERS or not command:
        script = _node_script(args, runner)
        return None if script is None else dist_of(Path(script))
    if runner in _PACKAGE_RUNNERS:
        packages, positional = _runner_packages(args)
        if not packages and len(positional) > 1 and positional[0] in _NODE_RUNNERS:
            # `npx tsx <script>`: the script is the server.
            return dist_of(Path(positional[1]))
        # npx, bunx and pnpx run the package from their own cache, which
        # doctor cannot read; the npm global install is not what they run.
        return None
    on_path = shutil.which(command) if os.sep not in command else command
    return None if not on_path else dist_of(Path(on_path))


def _relative_server_path(entry: dict, command: str, args: list, runner: str) -> bool:
    """Whether the entry names its server by a relative path and gives no
    `cwd`, so the file it starts depends on the client's directory."""
    if isinstance(entry.get("cwd"), str) and entry.get("cwd"):
        return False
    if runner in _NODE_RUNNERS or not command:
        script = _node_script(args, runner)
    elif os.sep in command:
        script = command
    else:
        return False
    return bool(script) and not Path(script).expanduser().is_absolute()


def _extract_mcp_required_columns(dist_dir: Path) -> Optional[set[str]]:
    """Read REQUIRED_DOCS_COLUMNS from the MCP server's compiled
    sqlite-reader.js. Returns None when the constant can't be found —
    older MCP builds (pre-#145) don't declare it.
    """
    reader = dist_dir / "sqlite-reader.js"
    try:
        text = reader.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    m = _REQUIRED_DOCS_RE.search(text)
    if not m:
        return None
    return set(_DOC_COL_STRING_RE.findall(m.group(1)))


def _extract_mcp_required_concepts_columns(dist_dir: Path) -> Optional[set[str]]:
    """Read REQUIRED_CONCEPTS_COLUMNS from the MCP server's compiled
    sqlite-reader.js. Returns None when the constant is not declared: dists
    built before #494 cover only the `docs` table.
    """
    reader = dist_dir / "sqlite-reader.js"
    try:
        text = reader.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    m = _REQUIRED_CONCEPTS_RE.search(text)
    if not m:
        return None
    return set(_DOC_COL_STRING_RE.findall(m.group(1)))


def _extract_mcp_tool_names(dist_dir: Path) -> Optional[set[str]]:
    """Read the live tool names from the MCP server's compiled
    tool-registry.js. Returns None when the file can't be read or no tool
    names are found (older builds, or a moved registry).
    """
    registry = dist_dir / "tool-registry.js"
    try:
        text = registry.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    names = set(_MCP_TOOL_NAME_RE.findall(text))
    return names or None


def _extract_mcp_removed_tools(dist_dir: Path) -> set[str]:
    """Read the keys of the REMOVED_TOOLS tombstone map from the compiled
    tool-registry.js. Returns an empty set when absent (pre-tombstone builds).
    """
    registry = dist_dir / "tool-registry.js"
    try:
        text = registry.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return set()
    block = _MCP_REMOVED_BLOCK_RE.search(text)
    if not block:
        return set()
    return set(_MCP_REMOVED_KEY_RE.findall(block.group(1)))


def _scan_skill_tool_refs(skills_dir: Path) -> dict[str, set[str]]:
    """Map each referenced schist tool name to the set of skill files that
    reference it (via the `mcp__schist__<tool>` form), scanning all markdown
    under skills_dir. Files are recorded as paths relative to skills_dir
    (e.g. `learn/SKILL.md`) — every skill's file is named SKILL.md, so the
    bare basename would collapse distinct skills and hide which one to fix.
    """
    refs: dict[str, set[str]] = {}
    # os.walk(followlinks=True), not Path.rglob: shared skills are commonly
    # symlinked into the vault, and rglob does not descend into symlinked
    # directories — it would skip exactly the skills this check exists to scan.
    for root, _dirs, files in os.walk(skills_dir, followlinks=True):
        for fname in files:
            if not fname.endswith(".md"):
                continue
            md = Path(root) / fname
            try:
                text = md.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            rel = str(md.relative_to(skills_dir))
            for tool in _SKILL_TOOL_REF_RE.findall(text):
                refs.setdefault(tool, set()).add(rel)
    return refs


def _canonical_docs_columns() -> Optional[set[str]]:
    """Return the `docs` table column set defined by the bundled schema.sql.

    Materializes the schema in an in-memory SQLite and reads PRAGMA
    table_info — same source of truth ingest.py uses. Returns None on
    failure (missing schema.sql, malformed SQL — both are 'someone broke
    the install', distinct from skew).
    """
    return _canonical_table_columns("docs")


def _canonical_concepts_columns() -> Optional[set[str]]:
    """Return the `concepts` table column set defined by the bundled schema.sql."""
    return _canonical_table_columns("concepts")


def _canonical_table_columns(table: str) -> Optional[set[str]]:
    schema_path = Path(__file__).parent / "schema.sql"
    if not schema_path.exists():
        return None
    try:
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(schema_path.read_text(encoding="utf-8"))
            cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return cols or None


# ── MCP client spawn contract (#560) ─────────────────────────────────────
#
# mcp-server/src/tools.ts spawns the two CLI binaries to sync and reindex:
# `schistCliBin()` returns `process.env.SCHIST_BIN?.trim() || "schist"` (and
# the SCHIST_INGEST_BIN/"schist-ingest" pair), and Node's spawn() resolves a
# bare name against the SPAWNING PROCESS's PATH. A GUI- or launchd-launched
# client never reads the login shell's rc files, so a CLI installed the
# documented way (`uv tool install` / `pipx` → ~/.local/bin) is simply not
# on that PATH and every background push dies with `spawn schist ENOENT`.
#
# This is the failure this check exists for, and the reason it is not just
# another shutil.which(): doctor itself runs in the login shell, where the
# binary IS found. check_ingest_available and check_mcp_config both pass
# green while the server they describe cannot spawn anything — a check that
# structurally cannot observe the condition it is named for (#555's shape).
# So resolve against the GUI/launchd PATH, not ours.

# Documented launchd/systemd-user fallback when no user-domain override is set.
_GUI_FALLBACK_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"


def _gui_launch_path() -> str:
    """PATH a GUI/launchd-launched MCP client actually inherits."""
    if sys.platform == "darwin":
        try:
            out = subprocess.run(
                ["launchctl", "getenv", "PATH"],
                capture_output=True, **git_ops._GIT_TEXT, timeout=5,
            )
            # Unset prints nothing and still exits 0 — treat blank as unset
            # rather than as an empty PATH (`core.hooksPath=""` lesson: the
            # two are not the same thing, #545).
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    # getattr, not os.confstr: the function does not EXIST on Windows, and an
    # AttributeError here aborts the whole doctor run — run_doctor has no
    # per-check exception shield (#437, #441). ValueError/OSError cover an
    # unknown or unreadable confstr name on POSIX.
    confstr = getattr(os, "confstr", None)
    if confstr is not None:
        try:
            cs = confstr("CS_PATH")
            if cs:
                return cs
        except (ValueError, OSError):
            pass
    return _GUI_FALLBACK_PATH


def _resolve_like_spawn(configured: Optional[str], default_name: str,
                        search_path: str) -> tuple[Optional[str], bool]:
    """Mirror schistCliBin() + Node spawn() resolution.

    Returns (resolved_absolute_path_or_None, was_pinned). `was_pinned` is
    False for an env var that is absent, empty, or whitespace — `?.trim() ||`
    in tools.ts falls back to the bare name in all three cases, so reporting
    such a value as a pin would describe a resolution that never happens.
    """
    pinned = (configured or "").strip()
    if not pinned:
        return shutil.which(default_name, path=search_path), False
    # Node spawn(): a value containing a separator is used as a path
    # verbatim; a bare name goes through PATH lookup.
    if os.sep in pinned or (os.altsep and os.altsep in pinned):
        p = Path(pinned).expanduser()
        # A RELATIVE pin resolves against the CHILD's cwd — spawn() is called
        # with cwd=vaultRoot — not against doctor's. Checking it here would
        # answer a question about the wrong base directory, so report it as
        # unresolved rather than guessing; the remedy already says "absolute".
        if not p.is_absolute():
            return None, True
        if p.is_file() and os.access(p, os.X_OK):
            return str(p), True
        return None, True
    return shutil.which(pinned, path=search_path), True


# Directory fragments that mark an EPHEMERAL interpreter environment. A
# remedy must name a path the operator will still have tomorrow: doctor is
# routinely run via `uv run --with ./cli`, whose PATH prepends a throwaway
# venv under ~/.cache/uv/archive-v0/<hash>/bin. shutil.which() finds that
# copy first, so an un-filtered remedy tells the operator to pin a path uv
# prunes out from under them — a config that works until the next cache
# eviction, which is worse than the ENOENT it replaces.
_EPHEMERAL_BIN_MARKERS = (
    f"{os.sep}.cache{os.sep}uv{os.sep}",
    f"{os.sep}.cache{os.sep}pip{os.sep}",
    f"{os.sep}pip-build-env-",
    f"{os.sep}tmp{os.sep}",
)


def _stable_cli_path(name: str) -> Optional[str]:
    """Absolute path to `name` that is safe to write into a client config."""
    # ~/.local/bin is where both documented install methods land
    # (`uv tool install`, `pipx install`) and is stable across upgrades.
    preferred = Path.home() / ".local" / "bin" / name
    if preferred.is_file() and os.access(preferred, os.X_OK):
        return str(preferred)
    found = shutil.which(name)
    if found and not any(m in found for m in _EPHEMERAL_BIN_MARKERS):
        return found
    return None


def check_mcp_cli_spawn(vault_path: Optional[str]) -> CheckResult:
    """Can each registered MCP client actually spawn the schist CLIs?"""
    label = "MCP CLI spawn"
    entries = _discover_mcp_schist_entries(vault_path)
    if not entries:
        return CheckResult("SKIP", label, "skipped (no MCP client config with a schist entry)")

    gui_path = _gui_launch_path()
    # Where the binaries really are, found with OUR PATH — a legitimate use:
    # locating the install so the remedy can name an absolute path.
    installed = {
        name: _stable_cli_path(name)
        for name in ("schist", "schist-ingest")
    }
    # The "installed at all" verdict must not depend on the stability filter:
    # a CLI reachable only from an ephemeral env is still installed, and
    # reporting "not on PATH at all" there would be a false diagnosis.
    if not any(shutil.which(n) for n in ("schist", "schist-ingest")):
        return CheckResult(
            "FAIL", label,
            "neither `schist` nor `schist-ingest` is on PATH at all — no MCP client "
            "can sync or reindex",
            fix="Install the CLI: `uv tool install schist` (or `pipx install schist`), "
                "then re-run doctor.",
        )

    broken: list[str] = []
    ok: list[str] = []
    for cfg_path, entry_name, cfg in entries:
        env = cfg.get("env") if isinstance(cfg.get("env"), dict) else {}
        problems = []
        for var, default_name in (("SCHIST_BIN", "schist"),
                                  ("SCHIST_INGEST_BIN", "schist-ingest")):
            configured = env.get(var)
            configured = configured if isinstance(configured, str) else None
            resolved, was_pinned = _resolve_like_spawn(configured, default_name, gui_path)
            if resolved is not None:
                continue
            if was_pinned:
                pin = (configured or "").strip()
                sep_in_pin = os.sep in pin or bool(os.altsep and os.altsep in pin)
                if sep_in_pin and not Path(pin).expanduser().is_absolute():
                    problems.append(
                        f"{var}={configured!r} is a RELATIVE path — spawn() resolves it "
                        f"against the vault root, not the client's cwd; use an absolute path"
                    )
                else:
                    problems.append(f"{var}={configured!r} does not resolve to an executable")
            else:
                problems.append(
                    f"`{default_name}` not found on a GUI-launched client's PATH "
                    f"and {var} is not pinned"
                )
        if problems:
            broken.append(f"{entry_name} ({cfg_path}): " + "; ".join(problems))
        else:
            ok.append(entry_name)

    if broken:
        pins = "; ".join(
            f'"{var}": "{installed[name]}"'
            for var, name in (("SCHIST_BIN", "schist"), ("SCHIST_INGEST_BIN", "schist-ingest"))
            if installed.get(name)
        )
        return CheckResult(
            "FAIL", label,
            f"{len(broken)} MCP client entr{'y' if len(broken) == 1 else 'ies'} cannot spawn "
            f"the CLI when launched from a GUI (PATH={gui_path}): " + " | ".join(broken),
            fix="Pin absolute paths in each listed config's `env` block: "
                + (pins or "install the CLI to a stable location (`uv tool install schist`), "
                           "then set SCHIST_BIN / SCHIST_INGEST_BIN to those binaries")
                + ". Bare names resolve against the launching process's PATH, which for a "
                  "GUI/launchd client excludes ~/.local/bin.",
        )
    return CheckResult(
        "PASS", label,
        f"{len(ok)} MCP client entr{'y' if len(ok) == 1 else 'ies'} can spawn both CLIs "
        f"from a GUI-launched process ({', '.join(ok)})",
    )


# Loads better-sqlite3 as the server's files resolve it. The .node file is read
# at the first Database, not at import.
_NATIVE_PROBE = (
    "new (require('module').createRequire(process.argv[1])"
    "('better-sqlite3'))(':memory:').close()"
)
_NATIVE_PROBE_TIMEOUT = 30


def _probe_native_module(node: str, dist: Path,
                         env: dict[str, str]) -> subprocess.CompletedProcess:
    # From the root directory, so that a relative PATH or library path in the
    # entry cannot pick up a file from the directory doctor was started in.
    return subprocess.run(
        [node, "-e", _NATIVE_PROBE, str(dist / "markdown-parser.js")],
        env=env, cwd=os.sep, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        encoding="utf-8", errors="replace", timeout=_NATIVE_PROBE_TIMEOUT,
    )


def _compiler_library_dir() -> Optional[str]:
    """The directory of the libstdc++ that this shell's C++ compiler uses."""
    compiler = shutil.which(os.environ.get("CXX") or "g++")
    if not compiler:
        return None
    try:
        out = subprocess.run(
            [compiler, "-print-file-name=libstdc++.so.6"], capture_output=True,
            encoding="utf-8", errors="replace", timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    # A compiler that has none prints the bare name back.
    return os.path.dirname(os.path.normpath(out)) if os.path.isabs(out) else None


def _native_module_problem(entry: dict) -> Optional[tuple[str, str]]:
    """What stops `entry`'s node from loading its server's better-sqlite3, and
    the fix: ("", "") when it loads, None when there is nothing to run."""
    command = str(entry.get("command") or "")
    dist = _mcp_server_dist_dir(entry)
    if (dist is None or _runner_name(command) not in ("node", "nodejs")
            or (os.sep in command and not os.path.isabs(command))):
        return None
    # A relative script is read from the client's directory. Without an absolute
    # path to it, doctor would load modules from the directory it was started
    # in, which someone else may have written.
    args = entry.get("args") if isinstance(entry.get("args"), list) else []
    if not any(isinstance(p, str) and os.path.isabs(os.path.expanduser(p))
               for p in (_node_script(args), entry.get("cwd"))):
        return None
    block = entry.get("env") if isinstance(entry.get("env"), dict) else {}
    block = {k: _expand_mcp_vars(v, None)[0]
             for k, v in block.items() if isinstance(v, str)}
    env = {"HOME": str(Path.home()), "PATH": _gui_launch_path(), **block}
    # A version manager's node is on the shell's PATH only.
    node = shutil.which(command, path=env["PATH"]) or shutil.which(command)
    if node is None:
        return None
    result = _probe_native_module(node, dist, env)
    if result.returncode == 0:
        return "", ""

    lines = [line.strip() for line in result.stderr.splitlines()]
    start = next((i for i, line in enumerate(lines) if "Error" in line), 0)
    error = " ".join(itertools.takewhile(
        lambda line: line and not line.startswith("at "), lines[start:start + 4]))
    for value in block.values():
        if len(value) > 3:
            error = error.replace(value, "***")
    error = _printable(error[:300]) or f"node exited with status {result.returncode}"
    server = _printable(str(dist.parent))

    if "Cannot find module 'better-sqlite3'" in result.stderr:
        return ("better-sqlite3 is not installed",
                f"Run `npm install` for the server in {server}.")
    if not re.search(r"better_sqlite3\.node|better-sqlite3[/\\]lib", result.stderr):
        return (f"node failed before loading better-sqlite3: {error}",
                "Check the entry's command and environment.")
    fix = (f"Rebuild better-sqlite3 for the server in {server} "
           "(docs/getting-started.md, section 7).")
    directory = _compiler_library_dir()
    # Offered only after a load with it succeeded.
    if directory and _probe_native_module(
            node, dist, {**env, "LD_LIBRARY_PATH": directory}).returncode == 0:
        fix = (f'Set "LD_LIBRARY_PATH": "{_printable(directory)}" in the '
               f"entry's environment variables (it loads with that), or "
               f"{fix[0].lower()}{fix[1:]}")
    return error, fix


def check_mcp_native_module(vault_path: Optional[str]) -> CheckResult:
    """Can each configured server's node load that server's better-sqlite3?

    The server imports it lazily, so one that cannot be loaded still starts and
    then fails every call that reads the database. Only the user's own client
    configs are read: this runs the configured command, and a config inside the
    vault may have been written by someone else."""
    label = "MCP native module"
    loaded: list[str] = []
    problems: list[str] = []
    fixes: list[str] = []
    for path, name, entry in _discover_mcp_schist_entries(None):
        try:
            found = _native_module_problem(entry)
        except subprocess.TimeoutExpired:
            found = (f"loading better-sqlite3 did not finish in {_NATIVE_PROBE_TIMEOUT}s",
                     "Re-run doctor; a slow network file system can cause this.")
        except Exception as e:  # noqa: BLE001 — one bad entry must not stop doctor
            # The message can quote the entry's env, so only the type is shown.
            found = (f"could not be checked ({type(e).__name__})",
                     "Check the entry's command and environment.")
        if found is None:
            continue
        what, fix = found
        if not what:
            loaded.append(_printable(name))
        else:
            problems.append(f"{_printable(name)} ({path}): {what}")
            fixes.append(fix)
    if problems:
        return CheckResult(
            "WARN", label,
            "better-sqlite3 does not load for a client started outside a shell: "
            + " | ".join(problems), " ".join(dict.fromkeys(fixes)))
    if loaded:
        return CheckResult(
            "PASS", label,
            f"better-sqlite3 loads ({', '.join(loaded)})")
    return CheckResult(
        "SKIP", label,
        "skipped (no user-level MCP entry runs a local server with a node found here)")


_MCP_RULE_VERSION_RE = re.compile(r"CONNECTIONS_RULE_VERSION\s*=\s*(\d+)")


def check_mcp_connections_rule(vault_path: Optional[str]) -> CheckResult:
    """The MCP server and this CLI must read `## Connections` sections with
    the same rule: the server's writers check their output with it and
    update_note validates the edges it finds, so a server on another rule
    lets through edges ingest reads differently. Compares the built server's
    CONNECTIONS_RULE_VERSION (dist/markdown-parser.js) with ingest.py's."""
    from .ingest import CONNECTIONS_RULE_VERSION

    name = "MCP connection rule"
    fix = (
        "Upgrade the MCP server and the CLI together (`npm install -g @schist/mcp-server`, "
        "or `cd <schist>/mcp-server && npm run build` in a checkout), then restart the MCP client."
    )
    entry = _mcp_config_entry(vault_path)
    if entry is None:
        return CheckResult("SKIP", name, "skipped (no MCP config)")
    # A configured server whose rule cannot be read is reported, not
    # skipped: an old server is exactly the skew this check is for.
    dist_dir = _mcp_server_dist_dir(entry)
    command, args = _unwrap_env(
        str(entry.get("command") or ""),
        entry.get("args") if isinstance(entry.get("args"), list) else [],
    )
    runner = _runner_name(command)
    pinned = _npx_pinned_version(args) if runner in _PACKAGE_RUNNERS else None
    if pinned is not None:
        installed = None if dist_dir is None else _package_version(dist_dir)
        if installed != pinned:
            return CheckResult(
                "WARN", name,
                f"{runner} runs @schist/mcp-server@{pinned} from its own cache, which doctor "
                "cannot read, so its ## Connections rule is unknown"
                + ("" if installed is None else f" (the npm global install is {installed})"),
                fix=(
                    "Pin the MCP config to the version installed with the CLI, or drop the "
                    "pin, then restart the MCP client."
                ),
            )
    if dist_dir is None and _relative_server_path(entry, command, args, runner):
        return CheckResult(
            "WARN", name,
            "the configured MCP server is started from a relative path "
            f"({entry.get('command')!r} {entry.get('args')!r}) and doctor does not know the "
            "MCP client's working directory, so its ## Connections rule is unknown",
            fix=(
                "Use an absolute path to the server script in the MCP config (or set the "
                "entry's `cwd`), then restart the MCP client."
            ),
        )
    if dist_dir is None:
        return CheckResult(
            "WARN", name,
            "cannot find the configured MCP server's files "
            f"(command {entry.get('command')!r}), so its ## Connections rule is unknown",
            fix=fix,
        )
    try:
        text = (dist_dir / "markdown-parser.js").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return CheckResult(
            "WARN", name,
            f"cannot read {dist_dir / 'markdown-parser.js'}, so the configured MCP server's "
            "## Connections rule is unknown",
            fix=fix,
        )
    m = _MCP_RULE_VERSION_RE.search(text)
    if m is None:
        return CheckResult(
            "WARN", name,
            "the MCP server predates the shared ## Connections rule "
            f"(this CLI uses rule v{CONNECTIONS_RULE_VERSION})",
            fix=fix,
        )
    if int(m.group(1)) != CONNECTIONS_RULE_VERSION:
        return CheckResult(
            "WARN", name,
            f"the MCP server reads ## Connections sections with rule v{m.group(1)}, "
            f"this CLI with v{CONNECTIONS_RULE_VERSION}",
            fix=fix,
        )
    return CheckResult("PASS", name, f"in sync (rule v{CONNECTIONS_RULE_VERSION})")


def check_mcp_schema_alignment(vault_path: Optional[str]) -> CheckResult:
    """Detect MCP-server-vs-ingest schema skew before it surfaces as the
    misleading 'schist-ingest is older than this MCP server' error from
    ensureSchemaCurrent.

    Specifically catches the case where MCP's REQUIRED_DOCS_COLUMNS (or
    REQUIRED_CONCEPTS_COLUMNS) lists columns the current `schema.sql` does
    not define — i.e. the MCP dist was compiled against an older schema that
    has since dropped columns.
    The reverse case (canonical schema has columns MCP doesn't list) is
    intentional — MCP only declares the columns it reads, not the full
    table — so we don't flag it.

    SKIPs when no MCP entry is configured or the MCP dist predates the
    drift-detection feature (pre-#145).
    """
    dist_dir = _mcp_dist_dir_from_config(vault_path)
    if dist_dir is None:
        return CheckResult("SKIP", "MCP schema alignment", "skipped (no MCP config)")

    mcp_required = _extract_mcp_required_columns(dist_dir)
    if mcp_required is None:
        return CheckResult(
            "SKIP", "MCP schema alignment",
            f"skipped (REQUIRED_DOCS_COLUMNS not declared in {dist_dir / 'sqlite-reader.js'})",
        )

    canonical = _canonical_docs_columns()
    if canonical is None:
        return CheckResult(
            "FAIL", "MCP schema alignment",
            "could not read canonical schema.sql",
            "Reinstall schist: `uv tool install --reinstall --force <path-to-schist/cli>`.",
        )

    retired = sorted(mcp_required - canonical)
    in_sync = f"{len(mcp_required)} required docs columns"

    # The `concepts` table (#494). Dists built before it was declared have no
    # constant to read; they are checked on `docs` alone, as before.
    concepts_required = _extract_mcp_required_concepts_columns(dist_dir)
    if concepts_required is not None:
        canonical_concepts = _canonical_concepts_columns()
        if canonical_concepts is None:
            return CheckResult(
                "FAIL", "MCP schema alignment",
                "could not read canonical schema.sql",
                "Reinstall schist: `uv tool install --reinstall --force <path-to-schist/cli>`.",
            )
        retired += [f"concepts.{c}" for c in sorted(concepts_required - canonical_concepts)]
        in_sync += f", {len(concepts_required)} required concepts columns"

    if not retired:
        return CheckResult("PASS", "MCP schema alignment", f"in sync ({in_sync})")

    return CheckResult(
        "WARN", "MCP schema alignment",
        f"MCP expects retired columns: {', '.join(retired)}",
        fix=(
            "Rebuild the MCP server dist to align with the installed schist-ingest: "
            f"`cd <schist>/mcp-server && npm run build`, then restart Claude Code / "
            "Claude Desktop so they reload the new dist. "
            + _NPM_BUILD_NOTE +
            "(The skew direction makes the runtime error from `ensureSchemaCurrent` "
            "misleading — it always blames `schist-ingest`.)"
        ),
    )


# Match the baked fallback vocabularies in the compiled dist/tools.js (#414).
# `as const` is a POSTFIX type assertion tsc erases, so neither the source
# nor the emitted form carries a `name: annotation =` shape — deliberately NO
# `(?::[^=]*)?` colon arm here, unlike the sibling REQUIRED_DOCS_COLUMNS
# regex. The /review pass showed the colon arm is actively harmful: its
# `[^=]*` overlaps `\s*` (quadratic backtracking on an `=`-free tail after a
# prose mention like "DEFAULT_STATUSES:" — the memory-#152 O(n²) class,
# measured ×4 per input doubling), and with DOTALL it BRIDGES from a comment
# mention of the name across to the first `= [...]` anywhere later,
# extracting the wrong array. Without the arm, `\s*=` fails at the first
# non-ws non-`=` char — linear and unbridgeable. If a type annotation is
# ever added to the source constants, the pin test below fails loudly and
# this comment is the instruction manual. The non-greedy `\[(.*?)\]` stops
# at the first `]`, which also works on the `] as const` source form —
# test_doctor.py pins these regexes against the REAL tools.ts text so a
# refactor of the literals can't silently downgrade
# check_mcp_vocab_alignment to SKIP on the next build.
_MCP_DEFAULT_VOCAB_RES = {
    "connection_types": re.compile(
        r"DEFAULT_CONNECTION_TYPES\s*=\s*\[(.*?)\]", re.DOTALL
    ),
    "statuses": re.compile(
        r"DEFAULT_STATUSES\s*=\s*\[(.*?)\]", re.DOTALL
    ),
}
# Capture any quoted run of non-quote, non-whitespace chars — NOT restricted to
# [A-Za-z0-9_-]. The write-time validator (isRoundTrippableTarget /
# is_round_trippable_token) only requires non-empty + no SLUG_WS_CHARS, so a
# valid vocab entry like "applies-method-of.v2" or "cites/chapter" can exist;
# the old [A-Za-z0-9_-]+ class silently captured NOTHING for such an entry,
# making check_mcp_vocab_alignment report a false-PASS on real CLI↔MCP skew
# (#426). Captures are then filtered through is_round_trippable_token so the
# extraction stays semantically identical to what the writers actually accept.
_VOCAB_ENTRY_STRING_RE = re.compile(r"""['"]([^'"\s]+)['"]""")


def _extract_mcp_default_vocab(dist_dir: Path) -> Optional[dict]:
    """Read DEFAULT_CONNECTION_TYPES/DEFAULT_STATUSES from the MCP server's
    compiled tools.js. Returns None when either constant can't be found —
    older MCP builds (pre-#410) inlined the lists without names.
    """
    tools_js = dist_dir / "tools.js"
    try:
        text = tools_js.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    from .markdown_io import is_round_trippable_token

    vocab = {}
    for key, pattern in _MCP_DEFAULT_VOCAB_RES.items():
        m = pattern.search(text)
        if not m:
            return None
        # Keep only entries the write-time validator would accept, so a stray
        # neighboring JS string literal (should never occur in a well-formed
        # constant, but be defensive) can't masquerade as a vocab member (#426).
        vocab[key] = [
            e for e in _VOCAB_ENTRY_STRING_RE.findall(m.group(1))
            if is_round_trippable_token(e)
        ]
    return vocab


def check_mcp_vocab_alignment(vault_path: Optional[str]) -> CheckResult:
    """Detect version skew between the MCP dist's BAKED fallback vocabularies
    and this CLI's packaged default.yaml (#414).

    The repo pins the two with a test, but the pip CLI and npm MCP server
    version independently — an installed pair can re-skew with no repo test
    running, and a partial schist.yaml (omitting the key) then makes the two
    write paths enforce different vocabularies on the same vault: the #403
    failure mode, where MCP rejected a `references` edge `schist link`
    accepted. Compared as SETS — order can't change membership behavior.

    SKIPs when no MCP entry is configured or the dist predates the named
    constants (pre-#410).
    """
    dist_dir = _mcp_dist_dir_from_config(vault_path)
    if dist_dir is None:
        return CheckResult("SKIP", "MCP vocabulary alignment", "skipped (no MCP config)")

    mcp_vocab = _extract_mcp_default_vocab(dist_dir)
    if mcp_vocab is None:
        return CheckResult(
            "SKIP", "MCP vocabulary alignment",
            f"skipped (baked default vocabularies not declared in "
            f"{dist_dir / 'tools.js'} — dist predates #410)",
        )

    from .commands import _load_default_config

    # _load_default_config only handles the MISSING-file case itself; a
    # corrupt packaged default.yaml (yaml error, unreadable, non-mapping top
    # level) raises or returns a non-dict. run_doctor has no per-check
    # exception shield, so anything uncaught kills the whole diagnostic —
    # exactly when the "reinstall schist" FAIL below is the useful answer.
    try:
        cli_defaults = _load_default_config()
    except Exception:  # noqa: BLE001 — surface as FAIL so doctor never crashes
        cli_defaults = None
    if not isinstance(cli_defaults, dict):
        return CheckResult(
            "FAIL", "MCP vocabulary alignment",
            "could not read the packaged default.yaml",
            "Reinstall schist: `uv tool install --reinstall --force <path-to-schist/cli>`.",
        )
    skews = []
    for key in ("connection_types", "statuses"):
        cli_list = cli_defaults.get(key)
        if not isinstance(cli_list, list):
            return CheckResult(
                "FAIL", "MCP vocabulary alignment",
                f"could not read `{key}` from the packaged default.yaml",
                "Reinstall schist: `uv tool install --reinstall --force <path-to-schist/cli>`.",
            )
        cli_set = {str(x) for x in cli_list}
        mcp_set = set(mcp_vocab[key])
        mcp_only = sorted(mcp_set - cli_set)
        cli_only = sorted(cli_set - mcp_set)
        if mcp_only:
            skews.append(f"{key}: MCP-only {', '.join(mcp_only)}")
        if cli_only:
            skews.append(f"{key}: CLI-only {', '.join(cli_only)}")

    if not skews:
        return CheckResult(
            "PASS", "MCP vocabulary alignment",
            f"baked MCP defaults match this CLI's default.yaml "
            f"({len(mcp_vocab['connection_types'])} connection types, "
            f"{len(mcp_vocab['statuses'])} statuses)",
        )

    return CheckResult(
        "WARN", "MCP vocabulary alignment",
        f"baked default vocabularies skew from default.yaml — {'; '.join(skews)}",
        fix=(
            "The MCP dist and the installed CLI were built from different "
            "versions. On a partial schist.yaml (no explicit vocabulary key) "
            "the two write paths enforce DIFFERENT fallback vocabularies "
            "(#403/#414). Rebuild the MCP dist from the same checkout as the "
            "CLI: `cd <schist>/mcp-server && npm run build`, then restart "
            "Claude Code / Claude Desktop — or reinstall the older side. "
            + _NPM_BUILD_NOTE +
            "Vaults with an explicit `connection_types:`/`statuses:` key in "
            "schist.yaml are unaffected."
        ),
    )


# Match the `schemaVersion: <int>` entry of the INDEX_CONTRACT_FALLBACK
# object literal in the compiled dist/sqlite-reader.js. Non-greedy `\{(.*?)\}`
# is safe: the object nests arrays (brackets), never braces. The optional
# `(?::[^=]*)?` tolerates the source form's `: IndexContract` annotation so
# cli/tests/test_index_contract.py can pin this regex against the REAL
# sqlite-reader.ts text — a refactor of the literal there would otherwise
# silently downgrade the version leg of check_index_schema_version to
# "not declared".
_INDEX_CONTRACT_FALLBACK_RE = re.compile(
    r"INDEX_CONTRACT_FALLBACK(?::[^=]*)?\s*=\s*\{(.*?)\}", re.DOTALL,
)
_SCHEMA_VERSION_KEY_RE = re.compile(r"schemaVersion:\s*(\d+)")


def _extract_mcp_index_schema_version(dist_dir: Path) -> Optional[int]:
    """Read the index schema version the MCP server's compiled
    sqlite-reader.js was built with. Returns None when the constant can't be
    found — pre-slice-B builds (#130 D3) don't declare it.
    """
    reader = dist_dir / "sqlite-reader.js"
    try:
        text = reader.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    block = _INDEX_CONTRACT_FALLBACK_RE.search(text)
    if not block:
        return None
    m = _SCHEMA_VERSION_KEY_RE.search(block.group(1))
    return int(m.group(1)) if m else None


# ── Memory DB location (#565) ─────────────────────────────────────────────
#
# Mirrors MEMORY_DB_RELPATH / LEGACY_MEMORY_DB_RELPATH in
# mcp-server/src/sqlite-reader.ts. `.openclaw` is not a schist directory —
# the name arrived with the memory-v2 slice (#340/#349) and nothing else on a
# spoke writes there. The server no longer CREATES it, but still reads an
# existing one so an upgrade never makes 250+ recorded lessons invisible.
# Pinned against the TS literals by the drift test in test_doctor.py.
MEMORY_DB_RELPATH = (".schist", "memory", "agent-state.db")
LEGACY_MEMORY_DB_RELPATH = (".openclaw", "memory", "agent-state.db")


def _memory_entry_count(db: Path) -> Optional[int]:
    """Row count in agent_memory, or None if unreadable/not a schist memory DB."""
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return None
    try:
        row = con.execute("SELECT count(*) FROM agent_memory").fetchone()
        return int(row[0]) if row else None
    except (sqlite3.Error, ValueError, TypeError):
        return None
    finally:
        con.close()


def _memory_migration_fix(legacy: Path, canonical: Path) -> str:
    """The verified migration. `.backup` folds WAL content into ONE file (no
    -wal/-shm to move as a unit — a stray -wal beside a moved DB is replayed
    into it, corruption that passes integrity_check), and writing it under a
    temp name in the destination directory plus an atomic rename means the
    canonical path never appears half-written to a concurrent reader."""
    return (
        f"mkdir -p {canonical.parent} && "
        f"sqlite3 {legacy} \".backup '{canonical.parent}/.agent-state.db.new'\" && "
        f"mv {canonical.parent}/.agent-state.db.new {canonical} "
        f"# then confirm the counts match and {_legacy_cleanup(legacy)}"
    )


def _legacy_cleanup(legacy: Path) -> str:
    """Remove the legacy memory DB and its WAL siblings, and nothing else.
    `~/.openclaw` is OpenClaw's own directory on hosts that run it (agents/,
    identity/, workspace/, openclaw.json), so the cleanup must never name it."""
    return f"rm -f {legacy} {legacy}-wal {legacy}-shm"


def _unpinned_memory_db_clients(vault_path: Optional[str]) -> list[str]:
    """Registered MCP clients that do not pin SCHIST_MEMORY_DB (#564).

    memoryDbPath() derives from os.homedir(). A client whose sandbox remaps
    $HOME therefore resolves a PRIVATE memory DB that no other agent can read,
    with ids restarting at 1, and neither side errors — observed with Claude
    Science, which had 14 entries of its own while the machine DB had 256.
    Pinning the path is the only thing that prevents the fork.

    Reported factually, never escalated to a WARN on its own: most deployments
    have no sandboxed client, and warning every one of them about a hazard
    they do not have is how a health report teaches people to stop reading it.
    An actual fork is caught where it matters — add_memory returns the `db` it
    wrote to. Detecting it here would mean hardcoding one product's internal
    directory layout, which rots into a false PASS.
    """
    unpinned = []
    for _cfg_path, name, cfg in _discover_mcp_schist_entries(vault_path):
        env = cfg.get("env") if isinstance(cfg.get("env"), dict) else {}
        pinned = env.get("SCHIST_MEMORY_DB")
        # Same emptiness rule as the server: `?.trim() ||` means an
        # exported-but-empty value is unset, not a pin.
        if not (isinstance(pinned, str) and pinned.strip()):
            unpinned.append(name)
    return unpinned


def _memory_pin_clause(vault_path: Optional[str], canonical: Path) -> tuple[str, str]:
    """(message clause, fix clause) describing MCP clients' SCHIST_MEMORY_DB.

    The fix carries the literal value to paste. The pin lives in each host's
    own MCP config, so the value is this host's path: the canonical one even
    while a legacy DB is live (a pin to the legacy path would freeze the client
    there), resolved through symlinks so a home reached by an alias (HPC
    `/home/<u>` -> `/orcd/home/...`) gives the physical path. It must be a
    literal: building it from $HOME would defeat a pin whose purpose is to
    survive a remapped $HOME."""
    unpinned = _unpinned_memory_db_clients(vault_path)
    if not unpinned:
        return "", ""
    listed = ", ".join(unpinned)
    value = os.path.realpath(canonical)
    return (
        f" {len(unpinned)} MCP client entr"
        f"{'y' if len(unpinned) == 1 else 'ies'} ({listed}) do not pin "
        "SCHIST_MEMORY_DB, so a sandbox that remaps $HOME resolves a private "
        "memory DB no other agent can read.",
        f" Pin \"SCHIST_MEMORY_DB\": \"{value}\" in the env block of: {listed}.",
    )


def check_memory_db_path(vault_path: Optional[str]) -> CheckResult:
    """Is cross-project memory living under a schist-owned path?"""
    label = "Memory DB path"
    override = (os.environ.get("SCHIST_MEMORY_DB") or "").strip()
    if override:
        # Matches the server: `?.trim() ||`, so an empty value is unset and
        # falls through to the default resolution rather than pinning "".
        return CheckResult("PASS", label, f"pinned by SCHIST_MEMORY_DB={override}")

    home = Path.home()
    canonical = home / Path(*MEMORY_DB_RELPATH)
    legacy = home / Path(*LEGACY_MEMORY_DB_RELPATH)

    pin_msg, pin_fix = _memory_pin_clause(vault_path, canonical)

    if not legacy.exists():
        return CheckResult("PASS", label,
                           f"{canonical}.{pin_msg}" if pin_msg else str(canonical),
                           fix=pin_fix.strip() or None)

    legacy_n = _memory_entry_count(legacy)
    legacy_desc = f"{legacy} ({legacy_n} entries)" if legacy_n is not None else str(legacy)

    if canonical.exists():
        # Post-migration leftover, or writes that landed in the legacy file
        # between a `.backup` and the rename. Reads go to canonical now, so
        # anything only in the legacy file is unreachable.
        canonical_n = _memory_entry_count(canonical)
        return CheckResult(
            "WARN", label,
            f"reads resolve to {canonical}"
            + (f" ({canonical_n} entries)" if canonical_n is not None else "")
            + f", but a legacy {legacy_desc} is still on disk — entries only in the "
              "legacy file are now unreachable." + pin_msg,
            fix=f"Compare the counts; once {canonical} has everything, "
                f"{_legacy_cleanup(legacy)}. If the legacy file is AHEAD, re-run the "
                f"migration: {_memory_migration_fix(legacy, canonical)}" + pin_fix,
        )

    return CheckResult(
        "WARN", label,
        f"still reading the legacy {legacy_desc}. `.openclaw` is not a schist "
        f"directory; the canonical path is {canonical}. Nothing breaks until you "
        "migrate — the server reads an existing legacy DB on purpose so an "
        "upgrade never hides recorded entries." + pin_msg,
        fix=_memory_migration_fix(legacy, canonical) + pin_fix,
    )


def check_index_schema_version(vault_path: Optional[str],
                               db_path: Optional[str] = None) -> CheckResult:
    """Detect index-schema-VERSION skew — the axis the column-based 'MCP
    schema alignment' check cannot see (a version bump with no column the
    MCP reader SELECTs changes user_version only).

    Compares three values and names the direction-specific remedy:
      - the vault index's `PRAGMA user_version` (what the last completed
        ingest stamped),
      - the installed CLI's INDEX_SCHEMA_VERSION (what this schist-ingest
        stamps and get_db expects),
      - the schemaVersion baked into the configured MCP dist (what
        ensureSchemaCurrent expects).
    """
    label = "Index schema version"
    if not vault_path:
        return CheckResult("SKIP", label, "skipped (no vault)")
    if db_path is None:
        db_path = str(Path(vault_path) / ".schist" / "schist.db")
    if not Path(db_path).exists():
        return CheckResult("SKIP", label,
                           "skipped (no index DB yet — built on first read)")
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            stamped = conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error:
        return CheckResult("SKIP", label,
                           "skipped (index DB unreadable — see the SQLite check)")

    warnings: list[str] = []
    fixes: list[str] = []

    if stamped != 0 and stamped != INDEX_SCHEMA_VERSION:
        if stamped < INDEX_SCHEMA_VERSION:
            warnings.append(
                f"index is stamped v{stamped} but the installed schist-ingest "
                f"expects v{INDEX_SCHEMA_VERSION}"
            )
            fixes.append(
                "Rebuild the index: `schist-ingest --vault <vault> --db "
                "<vault>/.schist/schist.db` (readers also rebuild it "
                "automatically on next access)."
            )
        else:
            warnings.append(
                f"index is stamped v{stamped}, NEWER than the installed "
                f"schist-ingest (v{INDEX_SCHEMA_VERSION}) — something newer "
                "built it, and this CLI would downgrade it on rebuild"
            )
            fixes.append(
                "Upgrade schist: `uv tool install --reinstall --force "
                "<path-to-schist/cli>`."
            )

    dist_dir = _mcp_dist_dir_from_config(vault_path)
    mcp_version = _extract_mcp_index_schema_version(dist_dir) if dist_dir else None
    if mcp_version is not None and mcp_version != INDEX_SCHEMA_VERSION:
        if mcp_version > INDEX_SCHEMA_VERSION:
            warnings.append(
                f"MCP dist expects index schema v{mcp_version} but the installed "
                f"schist-ingest stamps v{INDEX_SCHEMA_VERSION} — MCP reads will "
                "rebuild once, recheck, and fail with the 'schist-ingest is older' error"
            )
            fixes.append(
                "Upgrade schist: `uv tool install --reinstall --force "
                "<path-to-schist/cli>`."
            )
        else:
            warnings.append(
                f"MCP dist expects index schema v{mcp_version} but the installed "
                f"schist-ingest stamps v{INDEX_SCHEMA_VERSION} — MCP reads will "
                "trigger a full index rebuild on every tool call"
            )
            fixes.append(
                "Rebuild the MCP server dist: `cd <schist>/mcp-server && npm run "
                "build`, then restart Claude Code / Claude Desktop. "
                + _NPM_BUILD_NOTE.rstrip()
            )

    if warnings:
        return CheckResult("WARN", label, "; ".join(warnings), " ".join(fixes))

    parts = [f"index v{stamped}" if stamped != 0 else "index unstamped (v0: pre-marker or ingest in flight)",
             f"schist-ingest v{INDEX_SCHEMA_VERSION}"]
    if mcp_version is not None:
        parts.append(f"MCP dist v{mcp_version}")
    return CheckResult("PASS", label, ", ".join(parts))


def check_skill_tool_references(vault_path: Optional[str]) -> CheckResult:
    """Catch skills that call schist MCP tools the installed server no longer
    exposes — the failure mode that surfaced as the `request_capabilities`
    removal (#72/#76) leaving dangling `mcp__schist__request_capabilities`
    calls in shared skills, which agents hit as a confusing runtime error.

    Cross-checks every `mcp__schist__<tool>` reference under
    `<vault>/shared/skills/` against the live tool set parsed from the
    installed MCP server's tool-registry.js. Known-removed tools (present in
    the REMOVED_TOOLS tombstone map) are reported distinctly from unknown
    names (likely typos or a rename the skill missed).

    SKIPs when no MCP entry is configured, no shared/skills directory exists,
    or the registry can't be parsed (older dist).
    """
    label = "Skill tool references"
    if not vault_path:
        return CheckResult("SKIP", label, "skipped (no vault path)")
    skills_dir = Path(vault_path) / "shared" / "skills"
    if not skills_dir.is_dir():
        return CheckResult("SKIP", label, "skipped (no shared/skills directory)")

    dist_dir = _mcp_dist_dir_from_config(vault_path)
    if dist_dir is None:
        return CheckResult("SKIP", label, "skipped (no MCP config)")

    live = _extract_mcp_tool_names(dist_dir)
    if live is None:
        return CheckResult(
            "SKIP", label,
            f"skipped (no tool names found in {dist_dir / 'tool-registry.js'})",
        )

    removed = _extract_mcp_removed_tools(dist_dir)
    refs = _scan_skill_tool_refs(skills_dir)
    stale = {tool: files for tool, files in refs.items() if tool not in live}
    if not stale:
        return CheckResult(
            "PASS", label,
            f"all skill tool references resolve ({len(refs)} distinct tools referenced)",
        )

    retired = {t: f for t, f in stale.items() if t in removed}
    unknown = {t: f for t, f in stale.items() if t not in removed}
    parts = []
    for t, f in sorted(retired.items()):
        parts.append(f"{t} (removed; in {', '.join(sorted(f))})")
    for t, f in sorted(unknown.items()):
        parts.append(f"{t} (unknown; in {', '.join(sorted(f))})")
    return CheckResult(
        "WARN", label,
        "skills reference tools the server does not expose: " + "; ".join(parts),
        fix=(
            "Update the offending skills under <vault>/shared/skills/ to stop "
            "calling these tools. Removed tools return a TOOL_REMOVED message "
            "explaining the replacement; unknown names are likely typos or a "
            "missed rename. Restart Claude Code / Claude Desktop after editing "
            "so they reload the skills."
        ),
    )


def run_doctor(vault_path: Optional[str], db_path: Optional[str],
               as_json: bool = False, hub_path: Optional[str] = None,
               authorized_keys: Optional[str] = None) -> list[CheckResult]:
    checks = [
        check_python(),
        check_node_for_host(vault_path, hub_path),
        check_uv(),
        check_git(),
        check_vault_exists(vault_path),
        check_vault_is_git(vault_path),
        check_vault_location(vault_path),
        check_schist_yaml(vault_path),
        check_sqlite(vault_path, db_path),
        check_note_readability(vault_path),
        check_post_commit_hook(vault_path),
        check_pre_commit_hook(vault_path),
        check_hooks_freshness(vault_path),
        check_hooks_path(vault_path),
        check_root_gitignore(vault_path),
        check_paper_citation_metadata(vault_path),
        check_stale_atomic_temps(vault_path),
        check_ingest_available(vault_path),
        check_spoke(vault_path),
        check_spoke_identity_env(vault_path),
        check_spoke_acl_drift(vault_path),
        check_spoke_sparse_axes(vault_path),
        check_mcp_config(vault_path),
        check_mcp_cli_spawn(vault_path),
        check_mcp_native_module(vault_path),
        check_mcp_schema_alignment(vault_path),
        check_mcp_connections_rule(vault_path),
        check_mcp_vocab_alignment(vault_path),
        check_memory_db_path(vault_path),
        check_vault_access(vault_path),
        check_index_schema_version(vault_path, db_path),
        check_skill_tool_references(vault_path),
    ]
    if hub_path:
        checks.append(check_hub_vault_yaml(hub_path))
        checks.append(check_hub_acl_drift(hub_path))
        checks.append(check_hub_axis_grants(hub_path))
        checks.append(check_hub_wildcard_writers(hub_path))
        checks.append(check_hub_pre_receive_hook(hub_path))
        checks.append(check_hub_key_pinning(hub_path, authorized_keys))
        checks.append(check_hub_sshd_acceptenv(hub_path))

    if as_json:
        data = []
        for r in checks:
            entry = {"status": r.status, "label": r.label, "message": r.message}
            if r.fix:
                entry["fix"] = r.fix
            data.append(entry)
        print(json.dumps(data, indent=2))
    else:
        for r in checks:
            line = f"[{r.status}] {r.label}: {r.message}"
            print(line)
            if r.fix:
                print(f"       Fix: {r.fix}")

    return checks


def doctor(args) -> None:
    vault_path = getattr(args, "vault", None)
    db_path = getattr(args, "db", None)
    if vault_path and not db_path:
        db_path = str(Path(vault_path) / ".schist" / "schist.db")
    as_json = getattr(args, "as_json", False)
    hub_path = getattr(args, "hub_path", None)
    authorized_keys = getattr(args, "authorized_keys", None)

    results = run_doctor(vault_path, db_path, as_json, hub_path=hub_path,
                         authorized_keys=authorized_keys)
    if any(r.status == "FAIL" for r in results):
        sys.exit(1)
