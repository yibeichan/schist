# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""schist CLI commands."""

import bisect
import errno
import json
import os
import re
import sqlite3
import tempfile
import sys
from datetime import date, datetime
from pathlib import Path

from . import git_ops, markdown_io, sqlite_query
from .ingest import (
    SchemaConfigError,
    _configured_content_roots,
    _ingest_into,
    in_skipped_dir,
    ingested_head_path,
    is_indexed_path,
    _normalize_concept_slug,
    _normalize_tag,
    CONNECTION_RE,
    connections_heading_near_misses,
    has_connections_heading,
    is_indexable_connection_type,
    normalize_newlines,
    note_body_offset,
    note_body_start_line,
    patch_frontmatter_flow_hashtags,
    scan_note_connections,
)


# `schist add` refuses a title whose slug starts with a date (#118); the viewer's
# proposal queue applies the same check when a proposal is filed. The regex is
# kept byte-identical to tools.ts for #338 parity; the `^-*` branch is
# unreachable here (slugify strips edge dashes) and live in TS.
TITLE_DATE_PREFIX_RE = re.compile(r'^-*\d{4}-\d{2}-\d{2}(-|$)')
TITLE_DATE_PREFIX_ERROR = (
    'title must not start with a YYYY-MM-DD date prefix — '
    'the filename already prefixes the date.'
)


def _reject_escaping_relpath(value: str, what: str):
    """Reject an absolute or `..`-carrying path argument before it is joined
    onto the vault root (#411). os.path.join DISCARDS the vault prefix when
    the second argument is absolute, so `--dir /tmp/x` wrote wherever it
    pointed with only a later git-commit warning as a symptom. Same textual
    rule as MCP create_note's directory guard (`includes("..") ||
    path.isAbsolute`) so the two writers reject the same shapes; the
    substring `..` test is deliberately broad for that parity.
    """
    if not value or '..' in value or os.path.isabs(value):
        print(
            f'Error: invalid {what}: must be relative and not contain ..',
            file=sys.stderr,
        )
        sys.exit(1)


def _assert_resolves_inside_vault(vault_path: str, candidate_path: str, what: str):
    """Fail unless candidate_path physically resolves inside the vault (#411)
    and outside its .git and .schist.

    The textual pre-check above catches `..`/absolute escapes; this catches
    the physical one — a symlink inside the vault pointing outside it, which
    no string check can see. The CLI sibling of MCP's resolvesInsideVault
    (add_connection) and withWriteLock's assertResolvesInside (#323).
    os.path.realpath, never Path.resolve() — resolve() raises RuntimeError
    (not OSError) on a symlink loop on Python ≤3.12 (#401) — and any error
    resolving counts as OUTSIDE, never as safe.
    """
    try:
        real_root = os.path.realpath(vault_path)
        real_candidate = os.path.realpath(candidate_path)
    except (OSError, RuntimeError) as e:
        print(f'Error: could not resolve {what} path: {e}', file=sys.stderr)
        sys.exit(1)
    if real_candidate != real_root and not real_candidate.startswith(real_root + os.sep):
        print(
            f'Error: {what} resolves outside the vault (symlink?)',
            file=sys.stderr,
        )
        sys.exit(1)
    if in_skipped_dir(Path(os.path.relpath(real_candidate, real_root))):
        print(f'Error: {what} resolves into .git or .schist', file=sys.stderr)
        sys.exit(1)


def _refuse_agent_file(vault_path: str, rel_path: str, remedy: str):
    """Exit before writing an agent-instruction file the hub would refuse from
    this spoke. `rel_path` is judged as git would commit it: odd spellings
    normalized and symlinked directories resolved.
    """
    from .writable import refused_agent_files
    parent, name = os.path.split(os.path.normpath(rel_path))
    committed = os.path.relpath(
        os.path.join(os.path.realpath(os.path.join(vault_path, parent)), name),
        os.path.realpath(vault_path),
    )
    if refused_agent_files(vault_path, [committed]):
        print(f"Error: coding agents load '{committed}' as instructions, in any letter case, so "
              f"the hub accepts it only from a '*' writer; {remedy}", file=sys.stderr)
        sys.exit(1)


# The CLI vault write lock moved to git_ops.vault_write_lock (#419): sync.py
# stages+commits too, and every git-index user must take the same lock.
_vault_write_lock = git_ops.vault_write_lock


def _default_schema_path() -> Path:
    """The packaged canonical schema config that ships inside the package.

    One source of truth for the path, so `_load_default_config`, `schema()`
    and the broken-install message in `_directories` cannot drift apart —
    and so a test can point all three at a deliberately broken stand-in.
    """
    return Path(__file__).resolve().parent / 'default.yaml'


def _load_default_config() -> dict:
    """Load the packaged default.yaml (the canonical default `schist init`
    copies into new vaults)."""
    import yaml

    default_schema = _default_schema_path()
    if not default_schema.exists():
        return {}
    return yaml.safe_load(default_schema.read_text(encoding='utf-8')) or {}


def _resolve_schema_config(vault_path: str) -> tuple[dict, bool]:
    """Load the vault's schist.yaml, falling back to the packaged default.

    Used by link() (via _connection_types) so the CLI's write-side vocabulary
    check reads the same config the MCP server and ingest validate against.

    Returns `(parsed, came_from_packaged_default)`. The flag exists because a
    fallback that re-reads `default.yaml` when the primary read ALREADY read
    it is both a wasted read and a TOCTOU window in which the file can change
    between the two parses (#578, fixed for ingest.py by #581; #583 here).
    """
    import yaml

    vault_schema = Path(vault_path) / 'schist.yaml'
    if vault_schema.exists():
        # A syntactically invalid file (stray tab, unclosed quote — the same
        # hand-edited scenario as the non-mapping case below) or an unreadable
        # one must die with a clean message, not a raw traceback. Do NOT fall
        # back to the packaged default here: a corrupt config silently
        # widening the vocabulary is worse than stopping.
        try:
            parsed = yaml.safe_load(vault_schema.read_text(encoding='utf-8'))
        except (yaml.YAMLError, OSError, UnicodeDecodeError) as e:
            print(f'Error: could not read schist.yaml: {e}', file=sys.stderr)
            sys.exit(1)
        # A non-mapping top level (hand-edited list/scalar) must degrade to
        # "no keys" — MCP's loadVaultConfig reads raw[key] as undefined on a
        # non-mapping and falls back to defaults; .get() on a list would
        # instead crash every command that resolves a vocabulary.
        return (parsed if isinstance(parsed, dict) else {}), False
    return _load_default_config(), True


def _load_schema_config(vault_path: str) -> dict:
    """Back-compat shape: just the parsed config. Callers that need to know
    whether the packaged default supplied it (to avoid re-reading the very
    file they already hold) use `_resolve_schema_config` instead."""
    return _resolve_schema_config(vault_path)[0]


def _connection_types(vault_path: str) -> list:
    """Resolve the connection-type vocabulary for a vault, mirroring the MCP
    server's loadVaultConfig/getStringList semantics (mcp-server/src/tools.ts)
    so `schist link` and `add_connection` accept exactly the same set:

    - a `connection_types` LIST in the vault's schist.yaml is used verbatim,
      including an explicit empty list — which therefore rejects every type,
      exactly as MCP's `connectionTypes.includes()` does;
    - an ABSENT or non-list `connection_types` (e.g. a partial hand-edited
      schist.yaml) falls back to the packaged default vocabulary rather than
      silently disabling the check — a missing key must not reopen #363.

    Empty/falsy entries are dropped to match getStringList's .filter(Boolean).
    """
    ct = _load_schema_config(vault_path).get('connection_types')
    if not isinstance(ct, list):
        ct = _load_default_config().get('connection_types') or []
    # Coerce BEFORE filtering, like getStringList's .map(String).filter(Boolean)
    # — filtering raw values drops falsy-but-stringifiable entries (an unquoted
    # 0 in YAML) that MCP accepts, skewing the two writers' vocabularies.
    # CAVEAT: str() only matches String() for strings and integers. Non-string
    # scalars diverge (None→'None' vs 'null', True→'True' vs 'true', a YAML
    # float 1.0→'1.0' vs '1') — but any such junk with whitespace is dropped
    # by the token filter below, and whitespace-free junk is at worst a
    # harmless extra token.
    # #413: an entry serializes into `- {type}: target`, so it must satisfy
    # the same single-token rule as a target — a whitespace-carrying entry
    # passes the membership check and then writes a line that never
    # round-trips (dead edge) or splits on read (forged entry): the
    # config-reachable version of the #398/#408 target holes. Warn-and-drop,
    # not hard-error — a junk entry must not brick every command; a dropped
    # type is simply rejected at write time by the membership check. The
    # empty string is dropped SILENTLY (getStringList .filter(Boolean)
    # parity). Pinned against MCP by schema/vocab-token-parity.json.
    kept = []
    for x in ct:
        s = str(x)
        if not s:
            continue
        if not markdown_io.is_round_trippable_token(s):
            print(
                f'Warning: ignoring connection_types entry {s!r}: not a '
                f'single whitespace-free token — a connection line using it '
                f'could never round-trip through the parser',
                file=sys.stderr,
            )
            continue
        if not is_indexable_connection_type(s):
            print(
                f'Warning: ignoring connection_types entry {s!r}: it does not '
                f'start with an ASCII letter or digit, so the connection rule '
                f'indexes no edge of this type',
                file=sys.stderr,
            )
            continue
        kept.append(s)
    return kept


def _statuses(vault_path: str) -> list:
    """Resolve the status vocabulary for a vault, with the same fallback
    semantics as _connection_types (see its docstring): a `statuses` LIST in
    the vault's schist.yaml is used verbatim (including an explicit empty
    list, which rejects every status); an absent or non-list key falls back
    to the packaged default rather than silently disabling the check.
    """
    st = _load_schema_config(vault_path).get('statuses')
    if not isinstance(st, list):
        st = _load_default_config().get('statuses') or []
    return [s for x in st if (s := str(x))]


def _directories(vault_path: str) -> list:
    """Resolve configured directory names with MCP loadVaultConfig parity.

    This mirrors `ingest._configured_content_roots` (#581). Keeping the two in
    the same shape matters because they answer the same question on the two
    sides of the same boundary: ingest decides what becomes a note, and
    `schema --validate` decides what gets checked. A vault whose default is
    read differently by the two is a vault whose index and its quality gate
    disagree.
    """
    parsed, from_default = _resolve_schema_config(vault_path)
    directories = parsed.get('directories')
    if not isinstance(directories, list):
        # The packaged canonical list is a DICT, so this branch is reached on
        # EVERY call for a vault with no schist.yaml — the common case. When
        # the config we already parsed IS default.yaml, reuse it rather than
        # reading the same file a second time (#578/#583).
        default = parsed if from_default else _load_default_config()
        canonical = default.get('directories') or {}
        if isinstance(canonical, dict):
            directories = list(canonical.values())
        elif isinstance(canonical, list):
            directories = canonical
        else:
            # A scalar would be iterated CHARACTERWISE by the comprehension
            # below, yielding roots like ['n', 'o', 't', ...]: every real
            # directory excluded, and no error. Drop to empty so the guard
            # underneath reports the broken install instead.
            directories = []
        if not directories:
            # Guarded INSIDE the fallback so an explicit `directories: []` in
            # schist.yaml is still honored: that is a list, so it never
            # reaches here. Reaching here means the packaged default is
            # missing or corrupt — a broken install, not a choice.
            #
            # Failing loud is the point. `schema --validate` uses this as its
            # content-root set, so an empty list makes it iterate zero
            # directories, call zero validators, and print "All documents
            # valid." over a vault full of violations (#583) — the silent
            # wrong answer that #581 fixed on the ingest side.
            raise SchemaConfigError(
                f'no content directories configured: {_default_schema_path()} defines '
                'no usable `directories`. The packaged schema config is missing or '
                'corrupt; reinstall the CLI '
                '(`uv tool install --reinstall <path-to-cli>`).',
            )
    return [str(value).rstrip('/') for value in directories if str(value).rstrip('/')]


def _unknown_concept_slugs(vault_path: str, db_path: str, slugs: list) -> list:
    """Slugs (already normalized) that neither the index nor a concept file knows.

    Mirrors the MCP `unknownConceptsError` (#940): a slug the vault lacks would
    be committed and minted as a stub concept node by the next ingest. The index
    is opened read-only; a concept file under a configured `concepts` directory
    (any case) covers a concept created since the last ingest. The check is
    skipped (returns []) when the index cannot answer, so writes stay possible
    before the first ingest.
    """
    candidates = list(dict.fromkeys(slugs))
    if not candidates:
        return []
    try:
        os.lstat(db_path)
    except FileNotFoundError:
        return []
    except OSError as e:
        print(
            f'[schist] concept existence check skipped, the index could not be read: '
            f'{errno.errorcode.get(e.errno, "error")} on the index path',
            file=sys.stderr,
        )
        return []
    try:
        # as_uri() percent-encodes `#`, `?` and `%` in the path.
        uri = Path(db_path).resolve().as_uri() + '?mode=ro'
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            known = {
                slug for slug in candidates
                if conn.execute('SELECT 1 FROM concepts WHERE slug = ?', (slug,)).fetchone()
            }
        finally:
            conn.close()
    except sqlite3.Error as e:
        if 'no such table: concepts' not in str(e):
            print(
                f'[schist] concept existence check skipped, the index could not be read: {e}',
                file=sys.stderr,
            )
        return []
    unknown = [slug for slug in candidates if slug not in known]
    if not unknown:
        return []
    try:
        # As MCP conceptFiles: a top-level `concepts` directory in any case,
        # whether or not schist.yaml lists it, minus README.md.
        stems = set()
        for entry in os.scandir(vault_path):
            if entry.name.casefold() != 'concepts' or not entry.is_dir():
                continue
            for f in Path(entry.path).rglob('*.md'):
                if f.name.casefold() != 'readme.md':
                    stems.add(_normalize_concept_slug(f.stem))
        unknown = [slug for slug in unknown if slug not in stems]
    except OSError:
        # A tree that cannot be listed leaves the index's answer as it is.
        pass
    return unknown


def add(args, vault_path: str, db_path: str):
    """Create a new note in the vault."""
    # Validate the status against the configured vocabulary before writing
    # (#407). MCP create_note has enforced this server-side since #276; an
    # unchecked status is indexed verbatim by ingest, hidden from every
    # --status filter, and blocks later MCP-side repair via update_note.
    # Like MCP, the bare default resolves to 'draft' only when the vault's
    # vocabulary includes it, else to the first configured status — so a
    # default-status `schist add` can't slip an out-of-vocabulary value
    # onto disk in a vault whose custom statuses exclude 'draft'.
    statuses = _statuses(vault_path)
    status = args.status
    if status is None:
        status = 'draft' if 'draft' in statuses else (statuses[0] if statuses else 'draft')
    if status not in statuses:
        allowed = ', '.join(statuses) if statuses else '(none configured)'
        print(
            f"Error: status '{status}' is not in the configured statuses: {allowed}",
            file=sys.stderr,
        )
        sys.exit(1)

    title = args.title
    body = args.body
    if body is None and not sys.stdin.isatty():
        body = sys.stdin.read()
    if body is None:
        body = ''

    slug = markdown_io.slugify(title)
    # An all-symbol title slugs to '' and would mint `<date>-.md` — a note id
    # MCP create_note refuses ("Title must contain at least one alphanumeric
    # character", the guard right beside the #118 one below). Same wording,
    # same accept-set.
    if not slug:
        print(
            'Error: title must contain at least one alphanumeric character',
            file=sys.stderr,
        )
        sys.exit(1)
    # Reject a title that starts with a YYYY-MM-DD date prefix, like MCP
    # create_note (#118): the filename already prefixes the date, so accepting
    # it mints a doubled-date note id the MCP write path refuses — a
    # cross-writer accept-set skew. Regex kept byte-identical to tools.ts for
    # #338 parity; the `^-*` branch is unreachable HERE (slugify strips edge
    # dashes) and live in TS (trim() leaves the dash a whitespace-leading
    # title slugs to).
    if TITLE_DATE_PREFIX_RE.match(slug):
        print(f'Error: {TITLE_DATE_PREFIX_ERROR}', file=sys.stderr)
        sys.exit(1)

    # #411: containment for --dir. Textual check BEFORE the join (an absolute
    # value makes os.path.join discard the vault prefix entirely), physical
    # check BEFORE makedirs (#418): realpath resolves a dangling symlink's
    # target without requiring it to exist, so an outside-pointing dangling
    # symlink is rejected as containment — the old makedirs-first order
    # crashed with an uncaught FileExistsError before the guard ever fired.
    # MCP has enforced both halves since #323; the CLI had neither.
    directory = str(args.directory)
    _reject_escaping_relpath(directory, 'directory')
    # Normalize + case-fold before the axis check: a bare prefix test lets
    # `--dir ./concepts` (top segment ".") and, on case-insensitive
    # filesystems, `--dir Concepts` slip a document-shaped note into the
    # reserved concept axis. normpath collapses "./" and casefold matches the
    # physical directory macOS/APFS would resolve to.
    if os.path.normpath(directory).split(os.sep)[0].casefold() == 'concepts':
        print(
            'Error: schist add writes document-shaped notes and cannot target '
            "'concepts'; use schist add-concept",
            file=sys.stderr,
        )
        sys.exit(1)
    # Normalized before anything touches the disk: a refused value must not
    # leave a freshly created directory behind.
    # A value that leaves nothing after normalization (`--tags "#"`) is an
    # error, as in create_note: writing `tags: []` with exit 0 would confirm a
    # tag the user never got. A stray empty piece next to real ones (`a, ,b`)
    # is still dropped.
    # (Comprehension walrus targets bind in this function's scope, so none of
    # them may reuse a name the rest of add() reads, such as `slug`.)
    tags_list = None
    concepts_list = None
    if args.tags:
        tags_list = [tag for t in args.tags.split(',') if (tag := _normalize_tag(t))]
        if not tags_list:
            print(
                'Error: --tags produced no valid tags after normalization '
                '(every value was empty or only "#")',
                file=sys.stderr,
            )
            sys.exit(1)
    if args.concepts:
        concepts_list = [
            norm for c in args.concepts.split(',') if (norm := _normalize_concept_slug(c))
        ]
        if not concepts_list:
            print(
                'Error: --concepts produced no valid concepts after normalization '
                '(every value was empty)',
                file=sys.stderr,
            )
            sys.exit(1)
        unknown = _unknown_concept_slugs(vault_path, db_path, concepts_list)
        if unknown:
            print(
                'Error: unknown concept slugs: '
                + ', '.join(json.dumps(slug) for slug in unknown)
                + '. Find an existing slug with `schist query "select slug from concepts"`, '
                'or create the concept with `schist add-concept` first.',
                file=sys.stderr,
            )
            sys.exit(1)
    today_str = date.today().isoformat()
    dest_dir = os.path.join(vault_path, directory)
    _assert_resolves_inside_vault(vault_path, dest_dir, 'directory')
    # Only the directory can make a dated note an agent file, so a collision
    # suffix added below does not change the answer.
    _refuse_agent_file(vault_path, os.path.join(directory, f'{today_str}-{slug}.md'),
                       'use another --dir')
    # exist_ok only suppresses EEXIST for a real directory — a regular file
    # or an in-vault-pointing DANGLING symlink at the path still raises
    # (#418). Refuse cleanly rather than create through/around the occupant.
    try:
        os.makedirs(dest_dir, exist_ok=True)
    except (FileExistsError, NotADirectoryError):
        print(
            f"Error: directory path '{directory}' is occupied by a "
            f'non-directory (a file or dangling symlink) — remove it or '
            f'choose another --dir',
            file=sys.stderr,
        )
        sys.exit(1)

    # Same-day same-title collision guard (#406), race-safe like the MCP
    # sibling (#408): candidate names in priority order — base, then an
    # HH-MM-SS suffix (local time, consistent with the local date.today() in
    # the filename), then a counter. The lexists pre-probe below only picks a
    # nice starting name (and steps AROUND a dangling symlink instead of
    # writing the note through it); the AUTHORITATIVE guard is the O_EXCL
    # ('x') write in the loop after it — a probe-then-open('w') is a TOCTOU,
    # so a concurrent `schist add` (or the MCP server) taking the same name
    # between probe and write would silently truncate the winner. open('x')
    # also refuses to follow any symlink, dangling included, atomically.
    def _candidates():
        yield f'{today_str}-{slug}.md'
        time_suffix = datetime.now().strftime('%H-%M-%S')
        yield f'{today_str}-{slug}-{time_suffix}.md'
        counter = 2
        while True:
            yield f'{today_str}-{slug}-{time_suffix}-{counter}.md'
            counter += 1

    candidates = _candidates()

    def _next_free():
        return next(
            c for c in candidates
            if not os.path.lexists(os.path.join(dest_dir, c))
        )

    filename = _next_free()

    fm = {'title': title, 'date': today_str, 'status': status}
    # Normalize on the write side so on-disk frontmatter matches what ingest
    # indexes (#399). MCP create_note already does this (#289 tags, #302
    # concepts); the CLI is the human-facing write path and must not diverge.
    # Reuse ingest's own normalizers so the two paths can never drift.
    if tags_list is not None:
        fm['tags'] = tags_list
    if concepts_list is not None:
        fm['concepts'] = concepts_list
    if args.file_ref:
        fm['file_ref'] = args.file_ref

    # O_EXCL write with retry — the authoritative collision guard (see the
    # candidate-generator comment above; mirrors MCP create_note's EEXIST
    # loop). A concurrent writer taking the probed name between probe and
    # write makes open('x') raise FileExistsError; advance to the next free
    # candidate instead of truncating. Capped like MCP's
    # MAX_COLLISION_RETRIES so a wedged filesystem can't spin forever.
    #
    # The WRITE sits inside the same lock acquisition as the commit (#419
    # /review follow-up). An earlier revision wrote outside the lock claiming
    # an unstaged file "can't be swept by someone else's pathspec'd git add"
    # — false: sync push stages DIRECTORY pathspecs (_scope_targets yields
    # `notes/`, not per-file specs), so a concurrent sync swept the on-disk
    # note into its own `sync(...)` commit (attribution lost; this add then
    # warned "nothing to commit" for a note that landed), and could even
    # hash a PARTIALLY WRITTEN file — O_EXCL makes the create atomic, not
    # the content write.
    max_collision_retries = 50
    with git_ops.vault_write_lock(vault_path):
        for attempt in range(max_collision_retries + 1):
            filepath = os.path.join(dest_dir, filename)
            if not os.path.lexists(filepath):
                git_ops.require_clean_write_path(vault_path, os.path.relpath(filepath, vault_path))
            try:
                markdown_io.write_note(filepath, fm, body, exclusive=True)
                break
            except markdown_io.ConnectionWriteError as e:
                print(f'Error: {e}', file=sys.stderr)
                sys.exit(1)
            except FileExistsError:
                if attempt == max_collision_retries:
                    print(
                        f"Error: could not find a free filename for "
                        f"'{today_str}-{slug}*.md' after {max_collision_retries} "
                        f"collision retries — extreme concurrent add contention "
                        f"on this title; retry, or vary the title.",
                        file=sys.stderr,
                    )
                    sys.exit(1)
                filename = _next_free()
            except OSError as e:
                # FileExistsError is handled above; anything else (EACCES on
                # a read-only dir, ELOOP, EMFILE) must be a clean error, not
                # a traceback — the lexists probe reads all of those as
                # "free", so the exclusive open is where they surface (the
                # CLI face of MCP pathTaken's #401 distinguish-error-kinds
                # rethrow).
                print(f'Error: could not write note: {e}', file=sys.stderr)
                sys.exit(1)

        rel_path = os.path.relpath(filepath, vault_path)
        ok, output = git_ops.commit(vault_path, f'add: {rel_path}', [rel_path])
    if not ok:
        print(f'Warning: git commit failed: {output}', file=sys.stderr)
    elif output.startswith(git_ops.HOOK_STALL_WARNING_PREFIX):
        # The commit landed (#364) — succeed, but tell the user the index
        # may lag the write.
        print(f'Warning: {output}', file=sys.stderr)
    _warn_unindexed_connections(filepath)

    print(rel_path)


def _warn_unindexed_connections(filepath: str) -> None:
    """Warn on stderr when a problem line (Markdown the connection rule does
    not follow) stops the `## Connections` section of the note just written
    from being indexed. write_note
    checks that the file reads the body's own edges, and both sides are empty
    for such a note, so the write succeeds. MCP create_note returns the same
    text as `connectionsWarning`."""
    try:
        with open(filepath, encoding='utf-8') as f:
            text = patch_frontmatter_flow_hashtags(f.read())
    except (OSError, UnicodeDecodeError):
        return
    _lines, scan = scan_note_connections(text)
    if scan.problem is None or scan.heading is None:
        return
    line, reason = scan.problem
    print(
        f'Warning: no connections are indexed from this note: line {line + 1}: '
        f'{reason}. The connection rule reads a ## Connections section only '
        'when the note holds Markdown it follows exactly; see schema/SCHEMA.md.',
        file=sys.stderr,
    )


def add_concept(args, vault_path: str, db_path: str):
    """Create a stable concept node in <concepts dir>/<slug>.md."""
    # The concept axis is matched casefolded, like MCP isConceptDirName and
    # ingest's is_concept, and the note is written under the configured
    # spelling (a `Concepts/` vault must not gain a second `concepts/`).
    concept_dir = next(
        (d for d in _directories(vault_path) if d.casefold() == 'concepts'),
        None,
    )
    if concept_dir is None:
        print(
            "Error: concept creation is disabled because 'concepts' is not "
            'a configured directory',
            file=sys.stderr,
        )
        sys.exit(1)

    slug = str(args.slug)
    # Parity with MCP create_concept: reject degenerate hyphen slugs (`-`,
    # `--foo`, `foo-`) and cap length so an over-long stem fails with a clear
    # message instead of an ENAMETOOLONG on write.
    if re.fullmatch(r'[a-z0-9]+(-[a-z0-9]+)*', slug) is None:
        print(
            'Error: slug must be lowercase alphanumeric words joined by single '
            'hyphens (pattern [a-z0-9]+(-[a-z0-9]+)*): no leading, trailing, or '
            'repeated hyphens',
            file=sys.stderr,
        )
        sys.exit(1)
    if len(slug) > 200:
        print(
            f'Error: slug must be at most 200 characters (got {len(slug)})',
            file=sys.stderr,
        )
        sys.exit(1)

    title = str(args.title)
    if not title.strip():
        print('Error: title must be a non-empty string', file=sys.stderr)
        sys.exit(1)

    body = args.body
    if body is None and not sys.stdin.isatty():
        body = sys.stdin.read()
    if body is None:
        body = ''
    # Same heading rule as ingest.parse_connections: a `## Connections`
    # shown inside a fenced code block, or a near-miss heading, yields no
    # edges, so it is allowed in a concept body.
    if has_connections_heading(body):
        print(
            'Error: concept nodes cannot contain an outgoing '
            '## Connections section',
            file=sys.stderr,
        )
        sys.exit(1)

    concept_tags = None
    if args.tags:
        # MCP create_concept (validateTags) refuses when ANY tag normalizes to
        # empty (`#`, `a,,b`); dropping it silently, or writing `tags: []`
        # with exit 0, would confirm a tag the user never got.
        normalized_tags = [_normalize_tag(value) for value in args.tags.split(',')]
        if not all(normalized_tags):
            print(
                'Error: tags must be a list of non-empty tags '
                '(a value was empty or only "#")',
                file=sys.stderr,
            )
            sys.exit(1)
        concept_tags = normalized_tags

    directory = concept_dir
    dest_dir = os.path.join(vault_path, directory)
    _assert_resolves_inside_vault(vault_path, dest_dir, 'concept directory')
    try:
        os.makedirs(dest_dir, exist_ok=True)
    except (FileExistsError, NotADirectoryError):
        print(
            f"Error: concept directory path '{directory}' is occupied by a "
            'non-directory',
            file=sys.stderr,
        )
        sys.exit(1)

    fm = {'title': title}
    if concept_tags is not None:
        fm['tags'] = concept_tags

    rel_path = f'{directory}/{slug}.md'
    _refuse_agent_file(vault_path, rel_path, 'use another slug')
    filepath = os.path.join(vault_path, rel_path)
    with git_ops.vault_write_lock(vault_path):
        if not os.path.lexists(filepath):
            git_ops.require_clean_write_path(vault_path, rel_path)
        try:
            markdown_io.write_note(filepath, fm, body, exclusive=True)
        except markdown_io.ConnectionWriteError as e:
            print(f'Error: {e}', file=sys.stderr)
            sys.exit(1)
        except FileExistsError:
            print(f'Error: concept already exists: {rel_path}', file=sys.stderr)
            sys.exit(1)
        except OSError as e:
            print(f'Error: could not write concept: {e}', file=sys.stderr)
            sys.exit(1)
        ok, output = git_ops.commit(
            vault_path,
            f'add concept: {rel_path}',
            [rel_path],
        )

    if not ok:
        print(f'Warning: git commit failed: {output}', file=sys.stderr)
    elif output.startswith(git_ops.HOOK_STALL_WARNING_PREFIX):
        print(f'Warning: {output}', file=sys.stderr)
    print(rel_path)


def link(args, vault_path: str, db_path: str):
    """Add a connection between two documents."""
    # Validate the connection type against the configured vocabulary before
    # writing (#397). MCP add_connection has enforced this since #304; the CLI
    # writing unchecked types was the root cause of #363 (notes made
    # un-editable via update_note by out-of-vocabulary edges). _connection_types
    # mirrors the MCP server's resolution so both accept the same set.
    connection_types = _connection_types(vault_path)
    if args.link_type not in connection_types:
        allowed = ', '.join(connection_types) if connection_types else '(none configured)'
        print(
            f"Error: connection type '{args.link_type}' is not in the configured "
            f"connection_types: {allowed}",
            file=sys.stderr,
        )
        sys.exit(1)

    # Reject a target carrying any str.splitlines() boundary before writing
    # (#405) — the CLI sibling of MCP add_connection's #398 guard. Such a
    # target serializes into `- type: target` and splits back into MORE than
    # one line on read, so ingest indexes a forged extra edge nobody wrote.
    # The context field is the parallel vector; it is flattened (not
    # rejected) by sanitize_context inside append_connection, matching the
    # MCP split of reject-target / sanitize-context.
    if markdown_io.contains_line_boundary(str(args.target)):
        print(
            'Error: target must not contain line-break characters '
            '(it would forge extra connection entries on read)',
            file=sys.stderr,
        )
        sys.exit(1)

    # A target must round-trip through CONNECTION_RE, whose target group is
    # ONE non-whitespace run (the pinned SLUG_WS_CHARS class). An empty
    # target lets the quoted context slide into the target slot on read —
    # indexing an edge whose target is caller-chosen context text — and a
    # whitespace-carrying target (space, tab, NBSP) writes a line the parser
    # never matches: `link` prints success and commits, but no edge is ever
    # indexed. Reject both instead of writing a dead or forgeable line.
    if not markdown_io.is_round_trippable_token(str(args.target)):
        print(
            'Error: target must be a non-empty token without whitespace '
            '(the connection line could not round-trip through the parser)',
            file=sys.stderr,
        )
        sys.exit(1)

    # A '['-leading target ([moltbook], [[wiki-note]]) passes both guards
    # above and matches CONNECTION_RE, but ingest.parse_connections SKIPS
    # bracket references — `link` would print success and commit while the
    # edge is never indexed, the same silent-no-op the round-trip guard
    # closes. Mirrors MCP validateConnectionTarget; the read-side TS/Python
    # divergence on pre-existing bracket lines is tracked in #415.
    if str(args.target).startswith('['):
        print(
            "Error: target must not start with '[' (bracket references are "
            'skipped by the indexer, so the edge would never be indexed)',
            file=sys.stderr,
        )
        sys.exit(1)

    # #411: same two-layer containment as add --dir — textual check before
    # the join, physical (realpath) check on the existing note so an in-vault
    # symlink pointing outside can't route the append through itself. MCP
    # add_connection has enforced both since #323.
    source_rel = str(args.source)
    _reject_escaping_relpath(source_rel, 'source')
    if os.path.normpath(source_rel).split(os.sep)[0].casefold() == 'concepts':
        print(
            'Error: concept nodes cannot be connection sources; connections '
            'point to concepts',
            file=sys.stderr,
        )
        sys.exit(1)
    if not source_rel.endswith('.md'):
        print(f'Error: source must be a .md note: {args.source}', file=sys.stderr)
        sys.exit(1)
    source_path = os.path.join(vault_path, source_rel)
    if not os.path.exists(source_path):
        print(f'Error: source not found: {args.source}', file=sys.stderr)
        sys.exit(1)
    _assert_resolves_inside_vault(vault_path, source_path, 'source')
    _refuse_agent_file(vault_path, source_rel, 'link from another note')

    # #412: append_connection is read → insert → whole-file rewrite; two
    # unserialized links on the same source both read the same base content
    # and the loser's edge silently vanishes. Hold the vault write lock
    # across the RMW AND the commit so each commit stages exactly its own
    # append (mirrors MCP holding its write mutex across the git commit).
    with _vault_write_lock(vault_path):
        # A symlinked note is refused, as MCP add_connection does: the append
        # would rewrite it as a regular file holding its target's content.
        # Checked under the lock, so the file checked is the file rewritten.
        if os.path.islink(source_path):
            print(f'Error: source is a symlink; refusing to write through it: {args.source}',
                  file=sys.stderr)
            sys.exit(1)
        # A parent directory may have been swapped since the check above.
        _assert_resolves_inside_vault(vault_path, source_path, 'source')
        git_ops.require_clean_write_path(vault_path, source_rel)
        try:
            markdown_io.append_connection(source_path, args.link_type, args.target, args.context,
                                           vault_root=vault_path)
        except markdown_io.ConnectionWriteError as e:
            print(f'Error: {e}', file=sys.stderr)
            sys.exit(1)

        ok, output = git_ops.commit(vault_path, f'link: {args.source} -{args.link_type}-> {args.target}', [args.source])
    if not ok:
        print(f'Warning: git commit failed: {output}', file=sys.stderr)
    elif output.startswith(git_ops.HOOK_STALL_WARNING_PREFIX):
        print(f'Warning: {output}', file=sys.stderr)

    print(f'Linked: {args.source} -{args.link_type}-> {args.target}')


def search(args, vault_path: str, db_path: str):
    """Full-text search across vault documents."""
    db = sqlite_query.get_db(vault_path, db_path)
    tags = [t.strip() for t in args.tags.split(',')] if args.tags else None
    results = sqlite_query.fts_search(db, args.query, limit=args.limit, status=args.status, tags=tags)
    db.close()

    if not results:
        print('No results.')
        return

    for r in results:
        parts = [r['id'], r['title'] or '', r['date'] or '', r['status'] or '', r['snippet'] or '']
        print(' | '.join(parts))


def query(args, vault_path: str, db_path: str):
    """Run a raw SELECT query."""
    db = sqlite_query.get_db(vault_path, db_path)
    result = sqlite_query.raw_query(db, args.sql)
    db.close()

    if args.as_json:
        rows = [dict(zip(result['columns'], row)) for row in result['rows']]
        print(json.dumps(rows, indent=2))
        return

    if not result['rows']:
        print('(no rows)')
        return

    # Pretty-print as table
    cols = result['columns']
    widths = [len(c) for c in cols]
    for row in result['rows']:
        for i, val in enumerate(row):
            widths[i] = max(widths[i], len(str(val)))

    header = ' | '.join(c.ljust(widths[i]) for i, c in enumerate(cols))
    sep = '-+-'.join('-' * w for w in widths)
    print(header)
    print(sep)
    for row in result['rows']:
        print(' | '.join(str(v).ljust(widths[i]) for i, v in enumerate(row)))


def build(args, vault_path: str, db_path: str):
    """Build the static viewer site (graph.json, search-index.json, index.html)."""
    from .viewer.build import ViewerPageMissing, write_site

    # get_db ingests first when the index is missing, empty or lacks tables;
    # the viewer builder then reads the same file.
    sqlite_query.get_db(vault_path, db_path).close()
    out_dir = args.out or os.path.join(vault_path, '.schist', 'data')
    try:
        try:
            roots = _configured_content_roots(Path(vault_path))
        except SchemaConfigError as exc:
            if getattr(args, 'require_fresh', False):
                raise
            print(f'Warning: the index may differ from the vault: {exc}', file=sys.stderr)
            roots = set()
        changed = [p for p in git_ops.uncommitted_markdown(vault_path)
                   if p == 'schist.yaml' or is_indexed_path(Path(p), roots)]
        head = git_ops.vault_head(vault_path)
        try:
            stamp = ingested_head_path(db_path).read_text(encoding='ascii').strip()
        except (OSError, UnicodeError):
            stamp = ''
        reason = None
        if changed:
            reason = f'uncommitted source changes ({", ".join(changed[:3])})'
        elif head and stamp and head != stamp:
            reason = 'the vault commit differs from the recorded ingest commit'
        if reason:
            print(f'Warning: the index may differ from the vault: {reason}.', file=sys.stderr)

        def verify_source(graph, search):
            from .viewer.build import build_graph, build_search_index
            if not head or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', stamp):
                raise SchemaConfigError('cannot verify freshness: missing vault HEAD or ingest commit; re-ingest first')
            # A HEAD stamp alone cannot distinguish a manual ingest of dirty
            # files from an ingest of the clean commit. Compare the actual export.
            with tempfile.TemporaryDirectory() as temp:
                fresh = sqlite3.connect(Path(temp) / 'verify.db')
                try:
                    skipped = _ingest_into(fresh, Path(vault_path).resolve(), Path(__file__).with_name('schema.sql'))
                    if skipped:
                        raise SchemaConfigError('cannot verify freshness: verification ingest skipped source files')
                    if build_graph(fresh) != graph or build_search_index(fresh) != search:
                        raise SchemaConfigError('the index may differ from the vault; re-ingest before building')
                except (OSError, sqlite3.Error) as exc:
                    raise SchemaConfigError(f'cannot verify freshness: {exc}') from exc
                finally:
                    fresh.close()

        write_site(Path(db_path), Path(out_dir), check_source=verify_source if getattr(args, 'require_fresh', False) else None)
    except ViewerPageMissing as e:
        # A broken install, like a missing default.yaml: main() prints it as
        # one Error: line rather than a traceback (#603).
        raise SchemaConfigError(str(e)) from e


def serve(args, vault_path: str, db_path: str):
    """Serve the viewer with its rebuild, agent and proposal API (viewer/serve.py)."""
    from .viewer.serve import serve as run

    sqlite_query.get_db(vault_path, db_path).close()
    run(vault_path, db_path, args.out, args.host, args.port,
        args.model, args.ollama_url, args.no_agent, getattr(args, 'no_pull', False))


def context(args, vault_path: str, db_path: str):
    """Print vault context summary."""
    db = sqlite_query.get_db(vault_path, db_path)

    doc_count = db.execute('SELECT count(*) FROM docs').fetchone()[0]
    concept_count = db.execute('SELECT count(*) FROM concepts').fetchone()[0]
    edge_count = db.execute('SELECT count(*) FROM edges').fetchone()[0]

    print(f'Documents: {doc_count}')
    print(f'Concepts:  {concept_count}')
    print(f'Edges:     {edge_count}')

    if args.depth in ('standard', 'full'):
        print('\n--- Last 10 documents ---')
        for row in db.execute('SELECT id, title, date, status FROM docs ORDER BY date DESC LIMIT 10').fetchall():
            print(f'  {row["date"] or "no-date"} | {row["title"]} [{row["status"]}]')

        print('\n--- Top 10 concepts by edge count ---')
        # alias_of mirrors MCP get_context's hotConcepts annotation (#489): a
        # duplicate ranking hot is the signal to consolidate onto its
        # canonical. Guarded because pre-alias-era indexes lack the table.
        has_aliases = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'concept_aliases'"
        ).fetchone() is not None
        alias_col = (
            ", (SELECT a.canonical_slug FROM concept_aliases a"
            "    WHERE a.duplicate_slug = c.slug"
            "    ORDER BY a.created_at DESC, a.canonical_slug ASC LIMIT 1) AS alias_of"
            if has_aliases else ", NULL AS alias_of"
        )
        rows = db.execute(f"""
            SELECT c.slug, c.title, count(e.id) AS cnt{alias_col}
            FROM concepts c
            LEFT JOIN edges e ON e.source = c.slug OR e.target = c.slug
            GROUP BY c.slug
            ORDER BY cnt DESC
            LIMIT 10
        """).fetchall()
        for row in rows:
            alias_note = f' (alias of {row["alias_of"]})' if row["alias_of"] else ''
            print(f'  {row["slug"]}: {row["title"]} ({row["cnt"]} edges){alias_note}')

    if args.depth == 'full':
        print('\n--- Tag frequency ---')
        tag_freq: dict[str, int] = {}
        for row in db.execute('SELECT tags FROM docs WHERE tags IS NOT NULL').fetchall():
            for tag in json.loads(row['tags']):
                tag_freq[tag] = tag_freq.get(tag, 0) + 1
        for tag, count in sorted(tag_freq.items(), key=lambda x: -x[1]):
            print(f'  {tag}: {count}')

        print('\n--- Last 10 edges ---')
        for row in db.execute('SELECT source, target, type, context FROM edges ORDER BY created_at DESC LIMIT 10').fetchall():
            ctx = f' "{row["context"]}"' if row['context'] else ''
            print(f'  {row["source"]} -{row["type"]}-> {row["target"]}{ctx}')

    db.close()


def schema(args, vault_path: str, db_path: str):
    """Print or validate schema."""
    import yaml

    # Find schema config
    vault_schema = os.path.join(vault_path, 'schist.yaml')
    # Canonical default ships inside the package — see cli/schist/default.yaml.
    # _default_schema_path() works for both editable and wheel installs; the
    # legacy <repo>/schema/default.yaml path was removed in the
    # flatten-spoke-dirs refactor (single source of truth).
    default_schema = str(_default_schema_path())

    schema_path = vault_schema if os.path.exists(vault_schema) else default_schema
    if not os.path.exists(schema_path):
        print('Error: no schema found', file=sys.stderr)
        sys.exit(1)

    if not args.validate:
        # Read only on the path that actually prints it. The validate path
        # below resolves its own directories through _directories(), so
        # parsing the file here as well was a read whose result was
        # discarded — the third read of default.yaml per `schema --validate`
        # invocation that #583 counted.
        try:
            with open(schema_path, encoding='utf-8') as f:
                cfg = yaml.safe_load(f)
        except UnicodeDecodeError as e:
            print(f'Error: could not read {schema_path}: not UTF-8 text ({e})',
                  file=sys.stderr)
            sys.exit(1)
        print(yaml.dump(cfg, default_flow_style=False).rstrip())
        return

    # Validate only configured content directories. Repository support files
    # (root README/SCHEMA docs, shared skills, CI docs) are not vault notes and
    # must not make the content validator permanently red.
    violations = []
    warnings: list[str] = []
    vault = Path(vault_path)
    content_roots = {
        Path(directory).parts[0].casefold()
        for directory in _directories(vault_path)
        if Path(directory).parts
    }
    # rglob follows file symlinks (any Python) and directory symlinks (<=3.12
    # patch releases before the glob reimplementation), so a symlink escaping
    # the vault would otherwise be read and validated — mixing external state
    # into the vault's health report. Follows the intent of ingest.py's #342
    # containment guard: skip anything whose real path escapes the vault or
    # resolves into a hidden dir (the startswith('.') filter below only
    # inspects the symlink's OWN path, not its target). NOTE: this uses the
    # startswith('.') hidden-dir rule, which is broader than ingest.py's
    # SKIP_DIRS={'.git','.schist'}; the difference is in the safe direction
    # (validate skips more than ingest indexes).
    vault_real = vault.resolve()
    for md_file in sorted(vault.rglob('*.md')):
        rel = md_file.relative_to(vault)
        if not rel.parts:
            continue
        if rel.name.casefold() == 'readme.md':
            continue
        if len(rel.parts) == 1:
            if rel.name.casefold() in {
                'readme.md', 'schema.md', 'tags.md', 'conventions.md',
            }:
                continue
        elif rel.parts[0].casefold() not in content_roots:
            continue
        if any(part.startswith('.') for part in rel.parts):
            continue
        # Skip escaping/excluded symlinks with a stderr WARN rather than
        # counting them as violations — this keeps the validate exit code
        # clean for legitimate symlinked content (e.g. shared skills).
        # resolve() raises RuntimeError (not OSError) on a symlink LOOP on
        # Python <=3.12 — the project floor — so both must be caught.
        try:
            resolved = md_file.resolve()
        except (OSError, RuntimeError) as e:
            print(f'  WARN: skipping {rel} — unresolvable path: {e}', file=sys.stderr)
            continue
        if not resolved.is_relative_to(vault_real):
            print(f'  WARN: skipping {rel} — resolves outside the vault (symlink)', file=sys.stderr)
            continue
        if any(part.startswith('.') for part in resolved.relative_to(vault_real).parts):
            print(f'  WARN: skipping {rel} — resolves into an excluded directory (symlink)', file=sys.stderr)
            continue
        # Skip non-note files (README, SCHEMA, TAGS, etc. at root level without frontmatter)
        try:
            note = markdown_io.read_note(str(md_file))
        except Exception:
            violations.append(f'{rel}: failed to parse')
            continue
        fm = note['frontmatter']
        if not fm.get('title') and not fm.get('topic') and not fm.get('concept'):
            violations.append(f'{rel}: missing title/topic/concept in frontmatter')
        # The connection rule reads ingest's view of the file, not
        # read_note's stripped body.
        try:
            raw_text = patch_frontmatter_flow_hashtags(md_file.read_text(encoding='utf-8'))
        except (OSError, UnicodeDecodeError):
            raw_text = ''
        file_lines, scan = scan_note_connections(raw_text)
        warnings.extend(_connections_rule_warnings(rel, raw_text, file_lines, scan))
        is_concept_path = (
            len(rel.parts) > 1
            and rel.parts[0].casefold() == 'concepts'
        )
        if is_concept_path:
            if re.fullmatch(r'[a-z0-9]+(-[a-z0-9]+)*', rel.stem) is None:
                violations.append(
                    f'{rel}: concept filename stem must match '
                    '[a-z0-9]+(-[a-z0-9]+)*',
                )
            # ingest resolves the slug from the `concept:` key when present and
            # only falls back to the stem otherwise, so a key that disagrees
            # with its own filename indexes the file under a DIFFERENT slug
            # than its name advertises (#478). That is the input that made
            # `concepts/aaa.md` carrying `concept: zzz` contend for `zzz`
            # (#479) — ingest now ranks the agreeing file higher, but validate
            # is the tool meant to surface the inconsistency rather than
            # silently resolve it. A blank key is reported too: ingest treats
            # it as "no key" on-axis, which is recoverable but not intended
            # (#482), and staying silent would leave the two tools disagreeing
            # about whether the file is well-formed.
            # Compare against the normalized stem, as ingest's stem_rank does.
            stem_slug = _normalize_concept_slug(rel.stem)
            if 'concept' in fm:
                raw_key = fm['concept']
                if not isinstance(raw_key, str) or not _normalize_concept_slug(raw_key):
                    violations.append(
                        f'{rel}: concept: key is empty or not a string — '
                        f'remove it or set it to {stem_slug!r}',
                    )
                else:
                    key_slug = _normalize_concept_slug(raw_key)
                    if key_slug != stem_slug:
                        violations.append(
                            f'{rel}: concept: key {key_slug!r} does not match '
                            f'filename stem {stem_slug!r} — ingest would index '
                            f'this file under {key_slug!r}',
                        )
            forbidden = sorted({
                'date', 'status', 'concepts', 'confidence', 'file_ref',
            } & fm.keys())
            if forbidden:
                violations.append(
                    f"{rel}: concept frontmatter contains document-only "
                    f"field(s): {', '.join(forbidden)}",
                )
            if scan.heading is not None:
                violations.append(
                    f'{rel}: concept nodes cannot have outgoing '
                    '## Connections sections',
                )
        elif 'concept' in fm:
            violations.append(
                f'{rel}: concept nodes must live under concepts/',
            )

    if warnings:
        print(f'{len(warnings)} warning(s):')
        for w in warnings:
            print(f'  WARN: {w}')
    if violations:
        print(f'{len(violations)} violation(s):')
        for v in violations:
            print(f'  {v}')
        sys.exit(1)
    else:
        print('All documents valid.')


def _legacy_connection_lines(body: str) -> list[tuple[int, dict]]:
    """The connection rule before CONNECTIONS_RULE_VERSION 2, kept only so
    `schema --validate` can show which edges the change adds or drops: lines
    split with str.splitlines() (VT, FF, NEL, U+2028 and others included),
    any line whose stripped text starts with `## Connections` opened the
    section, fences and HTML blocks were not tracked, and the section ended
    at the next line whose stripped text starts with `## `. Ingest applied it
    to python-frontmatter's stripped body. Returns (character offset of the
    line in `body`, edge) pairs."""
    edges: list[tuple[int, dict]] = []
    in_section = False
    offset = 0
    for raw_line in body.splitlines(keepends=True):
        line_offset = offset
        offset += len(raw_line)
        stripped = raw_line.strip()
        if stripped.startswith('## Connections'):
            in_section = True
            continue
        if in_section and stripped.startswith('## '):
            break
        if not in_section or not stripped.startswith('- '):
            continue
        m = CONNECTION_RE.match(stripped)
        if m:
            conn_type, target, quoted_ctx, dash_ctx = m.groups()
            if target.startswith('['):
                continue
            edges.append((line_offset, {
                'type': conn_type,
                'target': target,
                'context': quoted_ctx or dash_ctx or None,
            }))
    return edges


def _connections_rule_warnings(rel: Path, raw_text: str, lines: list[str], scan) -> list[str]:
    """Warn where the connection rule indexes less than a reader might expect:

    - when the note has a `## Connections` heading but holds Markdown the
      rule does not follow, so no connection is indexed from it: the line and
      the reason (the same text the MCP server's get_note returns);
    - each line whose stripped text starts with `## Connections` that is not
      the heading (near-miss text, indented), with the reason;
    - each edge the earlier rule indexed and the current one does not
      ("dropped"), and each edge indexed now that was not before ("added"),
      by running both rules on the note.

    `lines` and `scan` are scan_note_connections(raw_text). Line numbers are
    1-based in the file, frontmatter included. Linear in the note's size."""
    text = normalize_newlines(raw_text)
    body_start = note_body_start_line(text)
    out: list[tuple[int, str]] = []
    if scan.problem is not None and scan.heading is not None:
        out.append((
            scan.problem[0],
            f'no connections are indexed from this note: {scan.problem[1]}',
        ))
    heading = None if scan.heading is None else scan.heading - body_start
    # The heading is "later" for a reader only when the scan found it by
    # searching past the problem; a heading before the problem is the real
    # first section, and a second heading after it is not read.
    heading_follows_problem = (
        scan.problem is not None
        and scan.heading is not None
        and scan.heading > scan.problem[0]
    )
    for i, reason in connections_heading_near_misses(
        lines[body_start:], heading, problem=heading_follows_problem,
        section_failed=scan.problem is not None,
    ):
        out.append((
            body_start + i,
            f'line starting with "## Connections" is not a connections '
            f'heading ({reason})',
        ))

    # The earlier rule read python-frontmatter's stripped body and split it
    # on every splitlines() boundary; place each of its edges on the file
    # line that holds it, through a table of line start offsets.
    offset = note_body_offset(text)
    raw_body = text[offset:]
    lead = len(raw_body) - len(raw_body.lstrip())
    starts = [0]
    for ln in lines:
        starts.append(starts[-1] + len(ln) + 1)

    def file_line(body_offset: int) -> int:
        return bisect.bisect_right(starts, offset + lead + body_offset) - 1

    def key(idx: int, edge: dict) -> tuple:
        return (idx, edge['type'], edge['target'], edge['context'])

    old = {
        key(file_line(off), e)
        for off, e in _legacy_connection_lines(raw_body.strip())
    }
    new = {key(i, e) for i, e in scan.edges}
    for idx, ctype, target, _ctx in old - new:
        out.append((
            idx,
            f'connection "{ctype}: {target}" was indexed by the earlier '
            '## Connections rule and is not now (edge dropped)',
        ))
    for idx, ctype, target, _ctx in new - old:
        out.append((
            idx,
            f'connection "{ctype}: {target}" is indexed now but was not by '
            'the earlier ## Connections rule (edge added)',
        ))
    return [f'{rel}:{line + 1}: {msg}' for line, msg in sorted(out)]
