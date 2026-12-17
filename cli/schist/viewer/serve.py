# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""`schist serve`: the viewer site plus its local API, on loopback.

  GET  /api/status                  {built_at, built_head, vault_head, viewer_current,
                                     building, pulls, last_pull}
  POST /api/rebuild[?if_changed=1]  pull from the hub (a spoke), then rebuild the site
                                    (niced); 409 busy, 429 cooldown

On a spoke, a rebuild first runs `schist sync pull --lock-timeout 5`, so the
site includes other spokes' notes; `--no-pull` turns that off. A pull that
fails, times out or finds the write lock busy only means the rebuild uses what
is local: its outcome is reported, as `last_pull` in the status, and never
blocks the rebuild. A vault with uncommitted edits refuses to pull; it is not
autostashed from here.

A site is stale when the vault has moved past the commit it was built from,
or when it was built by different viewer code (`viewer_current` false: the
CLI was upgraded). The server rebuilds such a site when it starts, and the
timer's `if_changed` rebuild does not skip it.
  GET  /api/agent/status            {available, model, reason?}
  POST /api/agent/chat              SSE stream of agent events (see agent.py)
  GET  /api/proposals               pending and failed proposals
  POST /api/proposals/<id>/approve  write it through `schist add` / `schist link`
  POST /api/proposals/<id>/reject   optional JSON {reason, save_standard}: with
                                    save_standard, the reason is first written as a
                                    standard note through `schist add` (proposals.py)
  GET  /api/study/cards?view=...    study cards: due, new or all
  POST /api/study/grade             grade one card; needs `X-Schist-Study: 1`

The site holds the full text of every note, and approve writes to the vault,
so the server binds 127.0.0.1 by default and guards every request:
  * every request needs the access token, kept in <vault>/.schist/serve-token
    (mode 0600). Binding to 127.0.0.1 keeps other hosts out but not other
    users of this host, who can connect to its loopback ports. Opening the URL
    the server prints (`/?token=...`) sets an HttpOnly, SameSite=Strict cookie
    for the page; scripts send an `X-Schist-Token` header instead. Delete the
    file and restart to issue a new token;
  * the Host header must name this server on a loopback address (DNS rebinding);
  * every POST needs an `X-Schist-Rebuild: 1`, `X-Schist-Agent: 1` or
    `X-Schist-Study: 1` header. A custom header forces a CORS preflight, which
    this server never approves, so another site open in the browser cannot POST
    here.
"""

from __future__ import annotations

import hashlib
import hmac
import http.cookies
import http.server
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .. import study as study_mod
from ..sync import PULL_LOCK_BUSY_EXIT
from . import agent as agent_mod
from . import proposals as proposals_mod

COOLDOWN_S = 30
PULL_TIMEOUT_S = 60
PULL_LOCK_TIMEOUT_S = 5
BUILD_TIMEOUT_S = 300
MAX_BODY_BYTES = 256 * 1024
LOOPBACK_HOSTS = ('127.0.0.1', 'localhost', '[::1]')
TOKEN_FILE = 'serve-token'
# The commit a site was built from, and a fingerprint of the viewer code that
# built it. Two files, so a server that predates the fingerprint still reads
# the head file as it always has.
STALE_TEMP_AGE_S = 600     # a temp this old, with no live pid here, is a dead server's
HEAD_STAMP = 'viewer-built-head'
VIEWER_STAMP = 'viewer-built-version'


def viewer_fingerprint() -> str:
    """Hash of the files that decide what a build produces (the builder and
    the page it renders): a site built by other viewer code is stale even
    when the vault has not moved."""
    h = hashlib.sha256()
    for name in ('build.py', 'index.html'):
        h.update(Path(__file__).with_name(name).read_bytes())
    return h.hexdigest()[:16]


def load_or_create_token(vault: Path) -> str:
    """The access token in <vault>/.schist/serve-token, created on first use.
    A token file that other users can read is replaced, since they could
    already have read it."""
    path = Path(vault) / '.schist' / TOKEN_FILE
    try:
        if path.stat().st_mode & 0o077 == 0:
            token = path.read_text(encoding='utf-8').strip()
            if len(token) >= 32:
                return token
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    tmp = path.with_name(TOKEN_FILE + '.tmp')
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        f.write(token + '\n')
    os.replace(tmp, path)
    return token


def _pull_error(r: subprocess.CompletedProcess) -> str:
    """The line that says why a pull failed. `schist sync pull` leads with its
    own `Error: ...` line; git's output after it ends with advice ("and the
    repository exists.") that names no cause."""
    lines = [ln.strip() for ln in f'{r.stderr or ""}\n{r.stdout or ""}'.splitlines() if ln.strip()]
    pick = (next((ln for ln in lines if ln.startswith('Error:')), None)
            or next((ln for ln in lines if ln.startswith('fatal:')), None)
            or (lines[-1] if lines else f'exit {r.returncode}'))
    for prefix in ('Error: ', 'pull failed — ', 'pull failed: '):
        pick = pick.removeprefix(prefix)
    return pick[:300]


class ViewerServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, vault: Path, db: Path, out: Path, host: str, port: int,
                 agent: agent_mod.Agent | None, store: proposals_mod.ProposalStore,
                 token: str, pull: bool = True, runner=subprocess.run):
        self.vault, self.db, self.out = Path(vault), Path(db), Path(out)
        self.staging = self.out.with_name(self.out.name + '.staging')
        self.stamp = self.vault / '.schist' / HEAD_STAMP
        self.viewer_stamp = self.vault / '.schist' / VIEWER_STAMP
        self.fingerprint = viewer_fingerprint()
        self.agent, self.store = agent, store
        self.token = token
        self.pull_enabled = pull
        self.last_pull: dict | None = None
        self._run = runner   # injectable for tests
        self.build_lock = threading.Lock()
        self.chat_lock = threading.Lock()   # one question at a time
        self.last_manual = 0.0
        if ':' in host:
            self.address_family = socket.AF_INET6
        super().__init__((host, port), Handler)
        port = self.server_address[1]
        named = f'[{host}]' if ':' in host else host
        self.allowed_hosts = {f'{h}:{port}' for h in LOOPBACK_HOSTS} | {f'{named}:{port}'}
        # Cookies are not scoped by port, so the name carries it.
        self.cookie_name = f'schist_token_{port}'

    # -- site ---------------------------------------------------------------

    def vault_head(self) -> str:
        return self._git('rev-parse', 'HEAD')

    def _git(self, *args: str) -> str:
        r = subprocess.run(['git', '-C', str(self.vault), *args], capture_output=True,
                           encoding='utf-8', errors='replace')
        return r.stdout.strip() if r.returncode == 0 else ''

    def pulls(self) -> bool:
        return self.pull_enabled and (self.vault / '.schist' / 'spoke.yaml').exists()

    def pull(self) -> dict | None:
        """Pull from the hub before a rebuild. Never raises: the outcome is
        returned and kept as last_pull. None when this vault does not pull
        (not a spoke, or --no-pull). Caller holds build_lock."""
        if not self.pulls():
            return None
        before = self.vault_head()
        cmd = [sys.executable, '-m', 'schist', f'--vault={self.vault}', f'--db={self.db}',
               'sync', 'pull', f'--lock-timeout={PULL_LOCK_TIMEOUT_S}']
        try:
            r = self._run(cmd, capture_output=True, encoding='utf-8', errors='replace',
                          timeout=PULL_TIMEOUT_S, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            ok, message = False, f'pull timed out after {PULL_TIMEOUT_S} s; is the hub reachable?'
        else:
            if r.returncode == 0:
                # Commits that came from the hub: the upstream's, not HEAD's,
                # since a rebase also rewrites unpushed local commits.
                new = self._git('rev-list', '--count', f'{before}..@{{upstream}}') if before else ''
                n = int(new) if new.isdigit() else 0
                ok = True
                message = 'already up to date' if n == 0 else f'pulled {n} new commit{"s" if n != 1 else ""}'
            elif r.returncode == PULL_LOCK_BUSY_EXIT:
                ok, message = False, 'pull skipped: the vault write lock is busy'
            else:
                ok, message = False, f'pull failed: {_pull_error(r)}'
        self.last_pull = {'at': time.time(), 'ok': ok, 'message': message}
        return self.last_pull

    def status(self) -> dict:
        page = self.out / 'index.html'
        return {
            'built_at': page.stat().st_mtime if page.exists() else None,
            'built_head': self._read(self.stamp),
            'vault_head': self.vault_head(),
            'viewer_current': self._read(self.viewer_stamp) == self.fingerprint,
            'building': self.build_lock.locked(),
            'pulls': self.pulls(),
            'last_pull': self.last_pull,
        }

    def sweep_stale_temps(self) -> None:
        """Remove the stamp temp files that a killed server left in the stamps'
        directory (_write_atomic names them .<stamp>.<pid>.<tid>.tmp). Best
        effort, it never raises. A temp stays unless its pid is not running
        here and it is older than STALE_TEMP_AGE_S: the vault may be shared
        with a server on another host, whose pid means nothing here."""
        for stamp in (self.stamp, self.viewer_stamp):
            pattern = re.compile(r'\.' + re.escape(stamp.name) + r'\.([0-9]{1,10})\.[0-9]+\.tmp')
            try:
                names = [p for p in stamp.parent.iterdir() if pattern.fullmatch(p.name)]
            except OSError:
                continue
            for tmp in names:
                try:
                    if tmp.is_dir() and not tmp.is_symlink():
                        continue
                    if time.time() - tmp.lstat().st_mtime < STALE_TEMP_AGE_S:
                        continue
                    if _pid_alive(int(pattern.fullmatch(tmp.name).group(1))):
                        continue
                    tmp.unlink(missing_ok=True)
                except (OSError, OverflowError, ValueError):
                    continue

    @staticmethod
    def _read(path: Path) -> str | None:
        try:
            return path.read_text(encoding='utf-8').strip()
        except OSError:
            return None

    def up_to_date(self, st: dict | None = None) -> bool:
        """Built from the vault's current commit by this viewer code."""
        st = st or self.status()
        return bool(st['built_head']) and st['built_head'] == st['vault_head'] and st['viewer_current']

    def build_if_needed(self) -> tuple[bool, str] | None:
        """At startup: build when there is no site, or when other viewer code
        built it (an upgraded CLI), which no vault-keyed trigger would
        otherwise notice. None when the site needed no build."""
        if (self.out / 'index.html').exists() and self.status()['viewer_current']:
            return None
        with self.build_lock:
            return self.rebuild()

    def rebuild(self) -> tuple[bool, str]:
        """Build into a staging dir, then swap files in, page last, so a load
        mid-rebuild never pairs a new page with half-written data. Caller
        holds build_lock."""
        head = self.vault_head()
        shutil.rmtree(self.staging, ignore_errors=True)
        cmd = [sys.executable, '-m', 'schist', '--vault', str(self.vault), '--db', str(self.db),
               'build', '--out', str(self.staging)]
        if shutil.which('nice'):
            cmd = ['nice', '-n', '10', *cmd]
        try:
            r = subprocess.run(cmd, capture_output=True, encoding='utf-8', errors='replace',
                               timeout=BUILD_TIMEOUT_S,
                               stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            shutil.rmtree(self.staging, ignore_errors=True)
            return False, f'schist build timed out after {BUILD_TIMEOUT_S} s; the site was not changed'
        if r.returncode != 0:
            return False, (r.stderr or r.stdout)[-2000:]
        try:
            self.out.mkdir(parents=True, exist_ok=True)
            for name in sorted((p.name for p in self.staging.iterdir()), key=lambda n: n == 'index.html'):
                os.replace(self.staging / name, self.out / name)
            self.staging.rmdir()
            _write_atomic(self.stamp, head + '\n')
            _write_atomic(self.viewer_stamp, self.fingerprint + '\n')
        except OSError as e:
            return False, f'could not install the built site in {self.out}: {e}'
        return True, r.stdout[-2000:]


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (OverflowError, ValueError):   # not a pid this host could hold: not ours to judge
        return True
    except OSError:          # EPERM: it exists, under another user
        return True
    return True


def _write_atomic(path: Path, text: str) -> None:
    """Replace path's contents in one step: a reader sees the old text or the
    new, never the empty file an in-place write leaves while it runs."""
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.{threading.get_ident()}.tmp')
    try:
        tmp.write_text(text, encoding='utf-8')
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


class Handler(http.server.SimpleHTTPRequestHandler):
    server: ViewerServer

    def __init__(self, request, client_address, server):
        super().__init__(request, client_address, server, directory=str(server.out))

    # -- plumbing -----------------------------------------------------------

    def _host_ok(self) -> bool:
        if self.headers.get('Host') not in self.server.allowed_hosts:
            self.send_error(403, 'bad Host')
            return False
        return True

    def _token_ok(self) -> bool:
        """The request carries the access token, as a header or the cookie."""
        given = self.headers.get('X-Schist-Token')
        if given is None:
            jar = http.cookies.SimpleCookie()
            try:
                jar.load(self.headers.get('Cookie') or '')
            except http.cookies.CookieError:
                pass
            morsel = jar.get(self.server.cookie_name)
            given = morsel.value if morsel else None
        if given is not None and hmac.compare_digest(given.encode(), self.server.token.encode()):
            return True
        self.send_error(401, 'missing or wrong access token',
                        'Open the URL `schist serve` printed, or send an X-Schist-Token '
                        'header with the token in <vault>/.schist/serve-token.')
        return False

    def _guard(self) -> bool:
        return self._host_ok() and self._token_ok()

    def _login(self, url) -> bool:
        """`?token=<t>` on a GET: set the cookie and redirect to the bare path.
        Returns False when the query carries no token."""
        given = parse_qs(url.query).get('token')
        if not given:
            return False
        if not hmac.compare_digest(given[0].encode(), self.server.token.encode()):
            self.send_error(401, 'wrong access token')
            return True
        self.send_response(303)
        self.send_header('Location', url.path or '/')
        self.send_header('Set-Cookie', f'{self.server.cookie_name}={self.server.token}; Path=/; '
                                       'HttpOnly; SameSite=Strict; Max-Age=31536000')
        self.send_header('Content-Length', '0')
        self.end_headers()
        return True

    def _json(self, code: int, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _content_length(self) -> int | None:
        """The declared body size, or None after answering 400 or 413."""
        try:
            n = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            n = -1
        if n < 0:
            self._json(400, {'ok': False, 'reason': 'bad Content-Length'})
            return None
        if n > MAX_BODY_BYTES:
            self._json(413, {'ok': False, 'reason': 'request too large'})
            return None
        return n

    def _body(self) -> dict | None:
        n = self._content_length()
        if n is None:
            return None
        try:
            body = json.loads(self.rfile.read(n) or b'{}')
        except ValueError:
            body = None
        if not isinstance(body, dict):
            self._json(400, {'ok': False, 'reason': 'body is not a JSON object'})
            return None
        return body

    def end_headers(self):
        if not self.path.startswith('/api/'):
            self.send_header('Cache-Control', 'no-cache')  # data changes on rebuild
        super().end_headers()

    def log_message(self, fmt, *args):
        if self.path.startswith('/api/') or (len(args) > 1 and str(args[1])[:1] in '45'):
            super().log_message(fmt, *args)

    # -- GET ----------------------------------------------------------------

    def do_HEAD(self):
        if self._guard():
            super().do_HEAD()

    def do_GET(self):
        if not self._host_ok():
            return
        url = urlsplit(self.path)
        if self._login(url) or not self._token_ok():
            return
        path = url.path
        if path == '/api/status':
            return self._json(200, self.server.status())
        if path == '/api/agent/status':
            if self.server.agent is None:
                return self._json(200, {'available': False, 'model': None,
                                        'reason': 'agent disabled (--no-agent)'})
            return self._json(200, self.server.agent.status())
        if path == '/api/proposals':
            return self._json(200, self.server.store.list())
        if path == '/api/study/cards':
            return self._study_cards(url)
        if path.startswith('/api/'):
            return self.send_error(404)
        return super().do_GET()

    # -- POST ---------------------------------------------------------------

    def do_POST(self):
        if not self._guard():
            return
        url = urlsplit(self.path)
        path = url.path
        if path == '/api/rebuild':
            if self.headers.get('X-Schist-Rebuild') != '1':
                return self.send_error(403, 'missing X-Schist-Rebuild header')
            return self._rebuild('1' in parse_qs(url.query).get('if_changed', []))
        if path == '/api/study/grade':
            if self.headers.get('X-Schist-Study') != '1':
                return self.send_error(403, 'missing X-Schist-Study header')
            return self._study_grade()
        if self.headers.get('X-Schist-Agent') != '1':
            return self.send_error(403, 'missing X-Schist-Agent header')
        if path == '/api/agent/chat':
            return self._chat()
        parts = path.strip('/').split('/')
        if len(parts) == 4 and parts[:2] == ['api', 'proposals'] and parts[3] in ('approve', 'reject'):
            return self._decide(parts[2], parts[3])
        return self.send_error(404)

    def _rebuild(self, timer: bool):
        srv = self.server
        if not srv.build_lock.acquire(blocking=False):
            return self._json(409, {'ok': False, 'reason': 'rebuild already running'})
        try:
            if not timer and time.time() - srv.last_manual < COOLDOWN_S:
                return self._json(429, {'ok': False, 'reason': f'cooldown {COOLDOWN_S}s'})
            if not timer:
                srv.last_manual = time.time()
            # Pull first, so the timer's unchanged check sees the hub's commits.
            pulled = srv.pull()
            st = srv.status()
            if timer and srv.up_to_date(st):
                return self._json(200, {'ok': True, 'skipped': 'unchanged', 'pull': pulled, **st})
            t0 = time.time()
            ok, log = srv.rebuild()
        finally:
            srv.build_lock.release()
        return self._json(200 if ok else 500, {'ok': ok, 'seconds': round(time.time() - t0, 2),
                                               'log': log, 'pull': pulled, **srv.status()})

    def _chat(self):
        srv = self.server
        body = self._body()
        if body is None:
            return
        if srv.agent is None:
            return self._json(404, {'ok': False, 'reason': 'agent disabled (--no-agent)'})
        messages = body.get('messages')
        if (not isinstance(messages, list) or not messages
                or not all(isinstance(m, dict) and isinstance(m.get('content'), str) for m in messages)
                or messages[-1].get('role') != 'user'):
            return self._json(400, {'ok': False, 'reason': 'messages must be {role, content} objects '
                                                           'ending with a user message'})
        if not srv.chat_lock.acquire(blocking=False):
            return self._json(409, {'ok': False, 'reason': 'the agent is answering another question'})
        try:
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Accel-Buffering', 'no')
            self.end_headers()
            gone = threading.Event()
            for event in srv.agent.run(messages, should_stop=gone.is_set):
                try:
                    self.wfile.write(b'data: ' + json.dumps(event).encode() + b'\n\n')
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    gone.set()   # the page pressed Stop or closed; end the loop
        finally:
            srv.chat_lock.release()
        self.close_connection = True

    def _decide(self, pid: str, action: str):
        srv = self.server
        # Approve takes no body: its size is still checked, but what it holds
        # is not read, so a client that sends text or nothing still approves.
        # Reject reads an optional JSON object {reason, save_standard}.
        if action == 'approve':
            n = self._content_length()
            if n:
                # The body stays unread; closing keeps it from being parsed as
                # the next request on a persistent connection.
                self.close_connection = True
            body = {} if n is not None else None
        else:
            body = self._body()
        if body is None:
            return
        try:
            if action == 'approve':
                p = srv.store.approve(pid)
            else:
                reason = body.get('reason', '')
                if not isinstance(reason, str) or not isinstance(body.get('save_standard', False), bool):
                    return self._json(400, {'ok': False, 'reason': 'reason must be a string and '
                                                                   'save_standard a boolean'})
                p = srv.store.reject(pid, reason=reason, save_standard=body.get('save_standard', False))
        except proposals_mod.ProposalError as e:
            return self._json(400, {'ok': False, 'reason': str(e)})
        standard = p.get('standard') or {}
        committed = p['status'] == proposals_mod.APPROVED or standard.get('status') == 'saved'
        ok = p['status'] in (proposals_mod.APPROVED, proposals_mod.REJECTED)
        # An approved proposal or a saved standard is a new commit: rebuild the
        # site in the background so it shows it. The build does not reindex;
        # the agent sees a new standard once the index has it (a spoke's
        # post-commit hook refreshes it). If a rebuild is already running it
        # may have started before the commit, so the page asks for another.
        rebuilding = committed and srv.build_lock.acquire(blocking=False)
        if rebuilding:
            def run():
                try:
                    srv.rebuild()
                finally:
                    srv.build_lock.release()
            threading.Thread(target=run, daemon=True).start()
        return self._json(200, {'ok': ok, 'rebuilding': rebuilding, **p})

    # -- study --------------------------------------------------------------

    def _study_cards(self, url):
        srv = self.server
        query = parse_qs(url.query)
        view = (query.get('view') or ['due'])[0]
        if view not in ('due', 'new', 'all'):
            return self._json(400, {'ok': False, 'reason': 'view must be due, new or all'})
        project = (query.get('project') or [''])[0].strip()
        today = date.today()
        cards = study_mod.load_cards(srv.vault)
        due = sum(1 for card in cards if study_mod.is_due(card, today))
        new = sum(1 for card in cards if card['state'] == 'new')
        if view == 'due':
            shown = [card for card in cards if study_mod.is_due(card, today)]
        elif view == 'new':
            shown = [card for card in cards if card['state'] == 'new']
        else:
            shown = list(cards)
        if project:
            shown = [card for card in shown if project in card['projects']]
        def order(card):
            # Due first (oldest first), then never-taught cards, then the rest.
            if card['state'] == 'new':
                group = 1
            elif study_mod.is_due(card, today):
                group = 0
            else:
                group = 2
            return (group, card['next'] or date.max, card['id'])

        shown.sort(key=order)
        return self._json(200, {
            'today': today.isoformat(),
            'view': view,
            'project': project,
            'counts': {'due': due, 'new': new, 'all': len(cards)},
            'cards': [study_mod.public_card(card) for card in shown],
        })

    def _study_grade(self):
        srv = self.server
        body = self._body()
        if body is None:
            return
        card_id, grade = body.get('id'), body.get('grade')
        expected_sha = body.get('body_sha')
        if not isinstance(card_id, str) or not card_id:
            return self._json(400, {'ok': False, 'reason': 'id must be a card id'})
        if grade not in study_mod.PAGE_GRADES:
            return self._json(400, {'ok': False, 'reason':
                                    'grade must be one of ' + ', '.join(study_mod.PAGE_GRADES)})
        if expected_sha is not None and not isinstance(expected_sha, str):
            return self._json(400, {'ok': False, 'reason': 'body_sha must be a string'})

        def check(relpath: str) -> None:
            # The hub would refuse this commit, so refuse it here first and
            # keep the failure one click away from the page instead of one
            # push later. ProposalError is the only thing the store raises.
            try:
                srv.store.check_writable(relpath)
            except proposals_mod.ProposalError as exc:
                raise study_mod.StudyError(str(exc)) from None

        try:
            card = study_mod.grade_card(
                srv.vault, card_id, grade, expected_sha=expected_sha,
                source='page', check=check,
            )
        except study_mod.StudyConflict as exc:
            return self._json(409, {'ok': False, 'reason': str(exc)})
        except study_mod.StudyBusy as exc:
            return self._json(503, {'ok': False, 'reason': f'vault is busy: {exc}'})
        except study_mod.StudyWriteError as exc:
            return self._json(500, {'ok': False, 'reason': str(exc)})
        except study_mod.StudyError as exc:
            return self._json(400, {'ok': False, 'reason': str(exc)})
        return self._json(200, {'ok': True, 'card': study_mod.public_card(card)})


def serve(vault: str, db: str, out: str | None, host: str, port: int,
          model: str, ollama_url: str, no_agent: bool, no_pull: bool = False) -> None:
    vault_p = Path(vault).resolve()
    out_p = Path(out) if out else vault_p / '.schist' / 'data'
    store = proposals_mod.ProposalStore(vault_p, Path(db))
    agent = None if no_agent else agent_mod.Agent(Path(db), store, model=model, ollama_url=ollama_url)
    token = load_or_create_token(vault_p)
    srv = ViewerServer(vault_p, Path(db), out_p, host, port, agent, store, token, pull=not no_pull)
    srv.sweep_stale_temps()
    built = srv.build_if_needed()
    if built is not None and not built[0]:
        if not (out_p / 'index.html').exists():
            print(f'Error: initial build failed:\n{built[1]}', file=sys.stderr)
            sys.exit(1)
        print(f'Warning: rebuilding the site for this viewer version failed; serving the '
              f'existing site:\n{built[1]}', file=sys.stderr)
    if host not in ('127.0.0.1', 'localhost', '::1'):
        print(f'Warning: serving on {host}: anyone who can reach this address and has the '
              'access token can read every note and approve proposals; the token travels '
              'over plain HTTP.', file=sys.stderr)
    named = f'[{host}]' if ':' in host else host
    print(f'schist viewer on http://{named}:{srv.server_address[1]}/?token={token} (agent: '
          f'{"off" if agent is None else model}; token also in {vault_p / ".schist" / TOKEN_FILE})',
          flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
