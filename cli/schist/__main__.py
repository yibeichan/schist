#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""schist CLI — agent-first knowledge graph."""

import argparse
import math
import os
import sys


def _seconds(value: str) -> float:
    """A finite, non-negative number of seconds. `nan` and `inf` parse as
    floats but would make a lock wait never time out."""
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        seconds = math.nan
    if not math.isfinite(seconds) or seconds < 0:
        raise argparse.ArgumentTypeError(f'expected a finite number of seconds >= 0, got {value!r}')
    return seconds


def _lock_hold_args(argv: list) -> "tuple[str, float, float] | None":
    """(vault, timeout, max_hold) when argv is exactly a well-formed
    `[--vault V] [--db D] lock hold [--timeout T] [--max-hold M]`, else None.

    The MCP server spawns `lock hold` for every write, so this skips the
    command modules' imports (about 0.1 s). Anything else, including --help,
    a bad value, an unknown option or a missing vault, returns None, and the
    full parser below then handles it, usage errors included.
    """
    def take(i: int, flag: str) -> "tuple[str | None, int]":
        tok = argv[i]
        if tok == flag:
            return (argv[i + 1], i + 2) if i + 1 < len(argv) else (None, i)
        return tok[len(flag) + 1:], i + 1  # --flag=value

    vault = os.environ.get('SCHIST_VAULT_PATH')
    i = 0
    while i < len(argv) and argv[i] != 'lock':
        tok = argv[i]
        flag = next((f for f in ('--vault', '--db')
                     if tok == f or tok.startswith(f + '=')), None)
        if flag is None:
            return None
        value, i = take(i, flag)
        if value is None:
            return None
        if flag == '--vault':
            vault = value
    if argv[i:i + 2] != ['lock', 'hold'] or not vault:
        return None
    opts = {'--timeout': 10.0, '--max-hold': 120.0}
    i += 2
    while i < len(argv):
        tok = argv[i]
        flag = next((f for f in opts if tok == f or tok.startswith(f + '=')), None)
        if flag is None:
            return None
        value, i = take(i, flag)
        try:
            opts[flag] = _seconds(value)
        except argparse.ArgumentTypeError:
            return None
    return vault, opts['--timeout'], opts['--max-hold']


def _accept_vault_options_after_subcommands(parser: argparse.ArgumentParser) -> None:
    """Let `--vault` and `--db` follow the subcommand too (`schist doctor
    --vault V`, `schist sync push --vault V`), as the docs write them.

    They were top-level only, so that form failed with "unrecognized
    arguments". Each subcommand parser, nested ones included, gets both with a
    SUPPRESS default: it sets the value only when the option is given after
    it, so `schist --vault V doctor` and SCHIST_VAULT_PATH work as before, and
    when both are given the one after the subcommand wins.
    """
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        for subparser in action.choices.values():
            taken = {flag for a in subparser._actions for flag in a.option_strings}
            if '--vault' not in taken:
                subparser.add_argument('--vault', default=argparse.SUPPRESS,
                                       help='Path to vault root (same as schist --vault)')
            if '--db' not in taken:
                subparser.add_argument('--db', default=argparse.SUPPRESS,
                                       help='Path to SQLite database (same as schist --db)')
            _accept_vault_options_after_subcommands(subparser)


def _escape_unencodable_output() -> None:
    """Show text the stream's codec cannot encode as backslash escapes.

    Under an ASCII locale a print() of an identity, key comment or path with
    non-ASCII characters otherwise aborts the command with UnicodeEncodeError
    partway through its output. Text the codec can encode is unchanged, and
    nothing read or parsed is affected: this only sets how output is written.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, 'reconfigure', None)
        if reconfigure is not None:
            reconfigure(errors='backslashreplace')


def main():
    _escape_unencodable_output()
    fast = _lock_hold_args(sys.argv[1:])
    if fast is not None:
        from . import lock_cmd
        sys.exit(lock_cmd.hold(*fast))

    from . import commands, doctor as doctor_mod, study as study_mod, sync

    parser = argparse.ArgumentParser(prog='schist', description='Agent-first knowledge graph CLI')
    # default None, then SCHIST_VAULT_PATH after parsing: `init` must tell a
    # typed --vault (its target) from the environment (which it ignores).
    parser.add_argument('--vault', default=None, help='Path to vault root (or set SCHIST_VAULT_PATH)')
    parser.add_argument('--db', default=None, help='Path to SQLite database (default: <vault>/.schist/schist.db)')

    sub = parser.add_subparsers(dest='command')

    # add
    p_add = sub.add_parser('add', help='Create a new note')
    p_add.add_argument('--title', required=True)
    p_add.add_argument('--body', default=None)
    p_add.add_argument('--tags', default=None, help='Comma-separated tags')
    p_add.add_argument('--concepts', default=None, help='Comma-separated concept slugs')
    p_add.add_argument('--file-ref', default=None, dest='file_ref', help='External file path/reference to index in frontmatter')
    # Default resolves in commands.add (#407): 'draft' when the vault's
    # vocabulary includes it, else the first configured status — mirroring
    # MCP create_note's resolved-default so a bare `schist add` can't write
    # an out-of-vocabulary status on a vault with custom statuses.
    p_add.add_argument('--status', default=None,
                       help="Note status (default: draft, or the vault's first configured status)")
    p_add.add_argument('--dir', default='notes', dest='directory')

    # add-concept
    p_add_concept = sub.add_parser(
        'add-concept',
        help='Create a stable concept node',
    )
    p_add_concept.add_argument('--slug', required=True,
                               help='Stable lowercase identifier matching [a-z0-9]+(-[a-z0-9]+)*')
    p_add_concept.add_argument('--title', required=True)
    p_add_concept.add_argument('--body', default=None)
    p_add_concept.add_argument('--tags', default=None, help='Comma-separated tags')

    # link
    p_link = sub.add_parser(
        'link',
        help='Add a connection from a document to another document or concept',
    )
    p_link.add_argument('--source', required=True)
    p_link.add_argument('--target', required=True)
    p_link.add_argument('--type', required=True, dest='link_type')
    p_link.add_argument('--context', default=None)

    # study
    p_study = sub.add_parser('study', help='Study cards: due, new, next, status, lint, grade')
    study_sub = p_study.add_subparsers(dest='study_action')
    for _name, _help in (('due', 'Cards due for review'),
                         ('new', 'Cards recorded but not taught yet')):
        _p = study_sub.add_parser(_name, help=_help)
        _p.add_argument('--today', default=None, help='YYYY-MM-DD (default: today)')
        _p.add_argument('--project', default=None,
                        help='List this project\'s cards first, then the others (not a filter)')
        _p.add_argument('--limit', type=int, default=0, help='At most N cards (default: all)')
    _p = study_sub.add_parser('status', help='Counts by state and project')
    _p.add_argument('--today', default=None, help='YYYY-MM-DD (default: today)')
    _p = study_sub.add_parser('lint', help='Check cards against the card standard (sections, links, detail)')
    _p.add_argument('--strict', action='store_true', help='Exit 1 if any card has a warning')
    _p = study_sub.add_parser('next', help='Compute the next review for one grade, write nothing')
    _p.add_argument('--state', required=True, choices=study_mod.STATES)
    _p.add_argument('--interval', required=True, type=int)
    _p.add_argument('--grade', required=True, choices=study_mod.GRADES)
    _p.add_argument('--today', default=None, help='YYYY-MM-DD (default: today)')
    _p = study_sub.add_parser('grade', help='Grade one card and commit the review fields')
    _p.add_argument('card', help='Card id, e.g. notes/<file>.md (a bare file name means notes/)')
    _p.add_argument('grade', choices=study_mod.GRADES)
    _p.add_argument('--body-sha', dest='body_sha', default=None,
                    help='Refuse with a conflict if the card no longer has this sha256')
    _p.add_argument('--source', default='session', choices=['session', 'page'],
                    help='Where the grade was given (recorded in the review log)')
    _p.add_argument('--note', default=None,
                    help='The user\'s answer, at most 200 characters, recorded in the log')
    _p.add_argument('--today', default=None, help='YYYY-MM-DD (default: today)')

    # search
    p_search = sub.add_parser('search', help='Full-text search')
    p_search.add_argument('query', help='Search query')
    p_search.add_argument('--limit', type=int, default=20)
    p_search.add_argument('--status', default=None)
    p_search.add_argument('--tags', default=None, help='Comma-separated AND filter')

    # query
    p_query = sub.add_parser('query', help='Run a SELECT query')
    p_query.add_argument('sql', help='SQL query (SELECT only)')
    p_query.add_argument('--json', action='store_true', dest='as_json')

    # build
    p_build = sub.add_parser('build', help='Build the static viewer site (graph, search index, page); it holds the full text of every note')
    p_build.add_argument('--require-fresh', action='store_true',
                         help='stop before writing the site if the index cannot be verified against the vault')
    p_build.add_argument('--out', default=None, help='Output directory (default: <vault>/.schist/data/)')

    # serve
    p_serve = sub.add_parser('serve', help='Serve the viewer on loopback with rebuild, a local read-only agent and its proposal queue')
    p_serve.add_argument('--host', default='127.0.0.1', help='Bind address (default 127.0.0.1). Other users of this host can reach 127.0.0.1 too; every request needs the access token either way')
    p_serve.add_argument('--port', type=int, default=8420)
    p_serve.add_argument('--out', default=None, help='Site directory (default: <vault>/.schist/data/)')
    p_serve.add_argument('--model', default=os.environ.get('SCHIST_AGENT_MODEL', 'qwen3.5:9b'), help='Ollama model for the agent')
    p_serve.add_argument('--ollama-url', default=os.environ.get('OLLAMA_HOST_URL', 'http://127.0.0.1:11434'), dest='ollama_url')
    p_serve.add_argument('--no-agent', action='store_true', dest='no_agent', help='Serve the site and rebuild endpoint only')
    p_serve.add_argument('--no-pull', action='store_true', dest='no_pull',
                         help='Rebuild from the local vault only; by default a spoke pulls from the hub first')

    # context
    p_context = sub.add_parser('context', help='Print vault context summary')
    p_context.add_argument('--depth', choices=['minimal', 'standard', 'full'], default='standard')

    # schema
    p_schema = sub.add_parser('schema', help='Print or validate schema')
    p_schema.add_argument('--validate', action='store_true')

    # doctor
    p_cleanup = sub.add_parser('cleanup-temps', help='Remove old atomic-write files from a quiescent vault')
    p_cleanup.add_argument('--writers-stopped', action='store_true', required=True,
                           help='confirm all writers on every host have stopped and will stay stopped during cleanup')

    p_doctor = sub.add_parser('doctor', help='Health check for schist setup')
    p_doctor.add_argument('--json', action='store_true', dest='as_json',
                          help='Output results as JSON')
    p_doctor.add_argument('--hub-path', dest='hub_path', default=None,
                          help='(hub) Path to a bare hub repo to run hub-mode checks against')
    p_doctor.add_argument('--authorized-keys', dest='authorized_keys', default=None,
                          help='(hub) authorized_keys file for the key-pinning check '
                               '(default: ~/.ssh/authorized_keys)')

    # init
    p_init = sub.add_parser('init', help='Initialize a vault (standalone, hub, or spoke)')
    p_init.add_argument('path', nargs='?', default=None,
                        help='(standalone) Path to new vault (default: current dir)')
    p_init.add_argument('--spoke', action='store_true', help='Initialize as spoke vault')
    p_init.add_argument('--hub', help='(spoke) Hub repository URL')
    p_init.add_argument('--scope', help='(spoke) Scope to sync: a directory path, or "global" for every content directory')
    p_init.add_argument('--identity', default=os.environ.get('SCHIST_IDENTITY'),
                        help='(spoke/standalone) Identity name (or set SCHIST_IDENTITY)')
    p_init.add_argument('--hub-path', dest='hub_path',
                        help='(hub) Path to the bare repo to create')
    p_init.add_argument('--name', help='(hub/standalone) Vault name for vault.yaml')
    p_init.add_argument('--participant', action='append',
                        help='(hub) Participant name (repeatable)')
    p_init.add_argument('--scope-prefix', default=sync._SCOPE_PREFIX_LEGACY_DEFAULT,
                        help='(deprecated, ignored) Retained for backward-compat; flat-convention hubs do not use a per-participant scope prefix')
    p_init.add_argument('--print-mcp-config', action='store_true', dest='print_mcp_config',
                        help='Print MCP server config and exit (no vault creation)')
    p_init.add_argument('--format', choices=['claude', 'cursor', 'opencode'], default='claude',
                        dest='mcp_format',
                        help='MCP config format (default: claude)')
    p_init.add_argument('--mcp-server-path', default=None, dest='mcp_server_path',
                        help='Path to mcp-server/dist/index.js (auto-detected if omitted)')

    # sync
    p_sync = sub.add_parser('sync', help='Sync spoke vault with hub')
    p_sync.add_argument(
        '--force', action='store_true',
        help='Clear stale git rebase/merge/index-lock state before syncing',
    )
    p_sync.add_argument(
        '--pull', action='store_true',
        help='With --force and no subcommand, pull before pushing',
    )
    sync_sub = p_sync.add_subparsers(dest='sync_action')
    p_sync_pull = sync_sub.add_parser('pull', help='Pull updates from hub')
    p_sync_pull.add_argument(
        '--lock-timeout', dest='lock_timeout', type=_seconds, default=None,
        help='Give up after this many seconds waiting for the vault write '
             'lock, changing nothing and exiting 75 (default: wait)',
    )
    p_sync_pull.add_argument(
        '--force', action='store_true', default=argparse.SUPPRESS,
        help='Clear stale git rebase/merge/index-lock state before pulling',
    )
    p_sync_pull.add_argument(
        '--autostash', action='store_true', default=False,
        help='Set uncommitted edits to tracked files aside, pull, and put them '
             'back (git pull --rebase --autostash). Without it a dirty tree '
             'refuses to pull.',
    )
    p_sync_push = sync_sub.add_parser('push', help='Push local changes to hub')
    p_sync_push.add_argument(
        '--force', action='store_true', default=argparse.SUPPRESS,
        help='Clear stale git rebase/merge/index-lock state before pushing',
    )
    push_mode = p_sync_push.add_mutually_exclusive_group()
    push_mode.add_argument(
        '--no-commit', dest='no_commit', action='store_true', default=argparse.SUPPRESS,
        help='Push existing commits only: never stage or commit uncommitted '
             'files, and do not refuse on a live index.lock. The MCP server '
             'commits each write itself and pushes with this.',
    )
    push_mode.add_argument(
        '--commit-only', dest='commit_only', action='store_true', default=argparse.SUPPRESS,
        help='Stage and commit uncommitted in-scope files, then stop without '
             'pushing.',
    )

    # hooks
    p_hooks = sub.add_parser('hooks', help='Manage installed git hooks')
    hooks_sub = p_hooks.add_subparsers(dest='hooks_action')
    p_hooks_reinstall = hooks_sub.add_parser(
        'reinstall',
        help='Refresh pre-commit and post-commit hooks from canonical templates',
    )
    p_hooks_reinstall.add_argument(
        '--force', action='store_true',
        help='Also overwrite hooks marked `# schist-hook-version: pinned` (opt-out marker)',
    )

    # lock: internal helper for the MCP server (hidden from help)
    p_lock = sub.add_parser('lock')  # no help=: argparse then omits it from the command list
    lock_sub = p_lock.add_subparsers(dest='lock_action')
    p_lock_hold = lock_sub.add_parser('hold')
    p_lock_hold.add_argument('--timeout', type=_seconds, default=10.0)
    p_lock_hold.add_argument('--max-hold', dest='max_hold', type=_seconds, default=120.0)

    # hub: filesystem-side ACL administration of a bare hub repo
    p_hub = sub.add_parser('hub', help='Administer a bare hub vault.yaml (filesystem)')
    hub_sub = p_hub.add_subparsers(dest='hub_action')

    p_hub_grant = hub_sub.add_parser('grant', help='Grant a participant write on a directory')
    p_hub_grant.add_argument('participant', help='Participant name')
    p_hub_grant.add_argument('--write', required=True, help='Directory scope to grant')
    p_hub_grant.add_argument('--hub-path', dest='hub_path', required=True,
                             help='Path to the bare hub repo')

    p_hub_revoke = hub_sub.add_parser('revoke', help='Revoke a participant write on a directory')
    p_hub_revoke.add_argument('participant', help='Participant name')
    p_hub_revoke.add_argument('--write', required=True, help='Directory scope to revoke')
    p_hub_revoke.add_argument('--hub-path', dest='hub_path', required=True,
                              help='Path to the bare hub repo')

    p_hub_part = hub_sub.add_parser('participant', help='Manage participants')
    part_sub = p_hub_part.add_subparsers(dest='participant_action')

    p_part_add = part_sub.add_parser('add', help='Add a participant')
    p_part_add.add_argument('name', help='New participant name')
    p_part_add.add_argument('--type', default='spoke', help='Participant type (default: spoke)')
    p_part_add.add_argument('--write', nargs='*', default=None, help='Write scopes to grant')
    p_part_add.add_argument('--read', nargs='*', default=None, help="Read scopes (default: ['*'])")
    p_part_add.add_argument('--hub-path', dest='hub_path', required=True,
                            help='Path to the bare hub repo')

    p_part_rename = part_sub.add_parser('rename', help='Rename a participant')
    p_part_rename.add_argument('old', help='Current participant name')
    p_part_rename.add_argument('new', help='New participant name')
    p_part_rename.add_argument('--hub-path', dest='hub_path', required=True,
                               help='Path to the bare hub repo')

    p_part_remove = part_sub.add_parser('remove', help='Remove a participant')
    p_part_remove.add_argument('name', help='Participant name')
    p_part_remove.add_argument('--yes', action='store_true', help='Confirm removal')
    p_part_remove.add_argument('--hub-path', dest='hub_path', required=True,
                               help='Path to the bare hub repo')

    # hub key: pin SSH keys to identities in authorized_keys (#502)
    p_hub_key = hub_sub.add_parser('key', help='Pin SSH keys to participant identities')
    key_sub = p_hub_key.add_subparsers(dest='key_action')

    p_key_add = key_sub.add_parser('add', help='Pin a public key to a participant')
    p_key_add.add_argument('participant', help='Participant name (must exist in hub vault.yaml)')
    p_key_add.add_argument('--key', help="Public key line ('<keytype> <base64> [comment]')")
    p_key_add.add_argument('--key-file', dest='key_file', help='Path to a .pub file')
    p_key_add.add_argument('--hub-path', dest='hub_path', required=True,
                           help='Path to the bare hub repo')
    p_key_add.add_argument('--authorized-keys', dest='authorized_keys', default=None,
                           help='authorized_keys file (default: ~/.ssh/authorized_keys)')
    p_key_add.add_argument('--any-repo', dest='any_repo', action='store_true',
                           help='Do not confine the key to --hub-path (identity-only pin)')

    p_key_list = key_sub.add_parser('list', help='List keys and their pinned identities')
    p_key_list.add_argument('--hub-path', dest='hub_path', default=None,
                            help='Optional: flag pins missing from hub vault.yaml')
    p_key_list.add_argument('--authorized-keys', dest='authorized_keys', default=None,
                            help='authorized_keys file (default: ~/.ssh/authorized_keys)')

    p_key_remove = key_sub.add_parser('remove', help='Remove keys pinned to a participant')
    p_key_remove.add_argument('participant', help='Participant name')
    p_key_remove.add_argument('--authorized-keys', dest='authorized_keys', default=None,
                              help='authorized_keys file (default: ~/.ssh/authorized_keys)')

    # hub security: toggle require_pinned_identity in the hub vault.yaml (#502)
    p_hub_sec = hub_sub.add_parser(
        'security', help='Toggle security.require_pinned_identity on the hub')
    p_hub_sec.add_argument('setting', choices=['require-pinned-identity'],
                           help='Which security setting to change')
    p_hub_sec.add_argument('state', choices=['on', 'off'], help='New state')
    p_hub_sec.add_argument('--hub-path', dest='hub_path', required=True,
                           help='Path to the bare hub repo')

    _accept_vault_options_after_subcommands(parser)
    args = parser.parse_args()
    args.vault_explicit = args.vault is not None
    if args.vault is None:
        args.vault = os.environ.get('SCHIST_VAULT_PATH')

    if not args.command:
        parser.print_help()
        sys.exit(1)

    # init: all modes (hub, spoke, standalone) routed through one helper so
    # the conflict matrix lives in one place.
    if args.command == 'init':
        sync._dispatch_init(args)
        sys.exit(0)

    # doctor: tolerates missing vault, runs before vault-required check
    if args.command == 'cleanup-temps':
        from .stale_temps import cleanup_temps
        if not args.vault:
            parser.error('cleanup-temps requires --vault or SCHIST_VAULT_PATH')
        try:
            for path in cleanup_temps(args.vault, writers_stopped=args.writers_stopped):
                print(doctor_mod._printable(str(path)))
        except OSError as exc:
            parser.exit(1, f'Could not finish temporary file cleanup: {doctor_mod._printable(str(exc))}\n')
        return

    if args.command == 'doctor':
        doctor_mod.doctor(args)
        sys.exit(0)

    # hub: filesystem ACL admin — needs --hub-path, not --vault
    if args.command == 'hub':
        from schist import hub_admin
        try:
            if args.hub_action == 'grant':
                hub_admin.cmd_grant(args)
            elif args.hub_action == 'revoke':
                hub_admin.cmd_revoke(args)
            elif args.hub_action == 'participant':
                if args.participant_action == 'add':
                    hub_admin.cmd_participant_add(args)
                elif args.participant_action == 'rename':
                    hub_admin.cmd_participant_rename(args)
                elif args.participant_action == 'remove':
                    hub_admin.cmd_participant_remove(args)
                else:
                    print('Usage: schist hub participant {add|rename|remove}', file=sys.stderr)
                    sys.exit(1)
            elif args.hub_action == 'key':
                from schist import hub_keys
                if args.key_action == 'add':
                    hub_keys.cmd_key_add(args)
                elif args.key_action == 'list':
                    hub_keys.cmd_key_list(args)
                elif args.key_action == 'remove':
                    hub_keys.cmd_key_remove(args)
                else:
                    print('Usage: schist hub key {add|list|remove}', file=sys.stderr)
                    sys.exit(1)
            elif args.hub_action == 'security':
                hub_admin.cmd_security(args)
            else:
                print('Usage: schist hub {grant|revoke|participant|key|security}', file=sys.stderr)
                sys.exit(1)
        except hub_admin.HubAdminError as e:
            print(f'Error: {e}', file=sys.stderr)
            sys.exit(1)
        sys.exit(0)

    vault_path = args.vault
    if not vault_path:
        print('Error: --vault required or set SCHIST_VAULT_PATH', file=sys.stderr)
        sys.exit(1)

    db_path = args.db or os.path.join(vault_path, '.schist', 'schist.db')

    # sync sub-dispatch
    if args.command == 'sync':
        if args.sync_action == 'pull':
            sync.sync_pull(args, vault_path, db_path)
        elif args.sync_action == 'push':
            sync.sync_push(args, vault_path, db_path)
        elif args.force:
            if args.pull:
                sync.sync_pull(args, vault_path, db_path)
            sync.sync_push(args, vault_path, db_path)
        else:
            print('Usage: schist sync [--force [--pull]] {pull|push}', file=sys.stderr)
            sys.exit(1)
        sys.exit(0)

    # hooks sub-dispatch
    if args.command == 'hooks':
        if args.hooks_action == 'reinstall':
            sync.hooks_reinstall(args, vault_path, db_path)
        else:
            print('Usage: schist hooks reinstall', file=sys.stderr)
            sys.exit(1)
        sys.exit(0)

    if args.command == 'lock':
        from . import lock_cmd
        if args.lock_action != 'hold':
            print('Usage: schist lock hold', file=sys.stderr)
            sys.exit(2)
        sys.exit(lock_cmd.hold(vault_path, args.timeout, args.max_hold))

    if args.command == 'study':
        study_mod.command(args, vault_path)
        sys.exit(0)

    dispatch = {
        'add': commands.add,
        'add-concept': commands.add_concept,
        'link': commands.link,
        'search': commands.search,
        'query': commands.query,
        'build': commands.build,
        'serve': commands.serve,
        'context': commands.context,
        'schema': commands.schema,
    }
    # `_directories()` raises SchemaConfigError on a broken install, and two
    # dispatched commands (add-concept, schema --validate) call it before any
    # of their own error handling. Uncaught, that reached the user as a raw
    # traceback — alarming for what is a "reinstall the CLI" condition, and
    # unparseable for an agent, which reads a traceback as an internal crash
    # rather than a recoverable one (#603). Caught HERE rather than at each
    # call site so a future caller of `_directories()` inherits the clean
    # message instead of re-opening the same hole one seam over.
    #
    # Deliberately NOT `except RuntimeError`: an unexpected RuntimeError is a
    # defect, and dressing it up as operator error would both hide the bug and
    # print reinstall advice for something reinstalling cannot fix.
    try:
        dispatch[args.command](args, vault_path, db_path)
    except commands.SchemaConfigError as e:
        print(f'Error: {e}', file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
