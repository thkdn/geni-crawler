#!/usr/bin/env python3
"""geni: Geni.com Family Tree Archiver

Archives your Geni.com family tree (ancestors, Max Family, configurable side branches,
full biographical/event JSON, photos, documents, mugshots, videos) via the official
Geni REST API v1 and exports a lossless raw archive + normalized JSON + Gramps-ready
GEDCOM 5.5.1 with local relative media paths.

Commands (normally through the .sh scripts):
  auth        configure OAuth token (Desktop flow -> token.txt, or --pkce -> oauth.json)
  preflight   live checks of auth, profile, ancestors/immediate-family, max-family & media
  seed        enqueue root ancestors + max-family (run does this itself the first time)
  run         process the queue; resumes; --limit N / --pick ID for pilots
  expand      enqueue 1-hop immediate-family for already-fetched ancestors (e.g. --side-gens all)
  status      offline progress report
  verify      completeness gates -> _meta/gates.geni.txt
  export      rebuild out/geni-tree.json, out/geni-tree.ged, _meta/manifest & SHA256SUMS from raw/

Everything generic (privacy guard, pacing, self-healing, ledger, resumable downloads,
exit codes) lives in core.py.
"""

import base64
import hashlib
import json
import os
import re
import secrets
import sys
import time
import urllib.parse
from pathlib import Path

import core
from core import Anomaly, Die

# Verified against Geni Profile API v1 docs.
# Explicitly includes about_me, detail_strings, events (omitted by default unless requested).
PROFILE_FIELDS = (
    'id,guid,url,profile_url,name,display_name,first_name,middle_name,last_name,'
    'maiden_name,suffix,nicknames,names,gender,is_alive,public,claimed,locked,'
    'big_tree,master_profile,relationship,birth,baptism,death,burial,cause_of_death,'
    'current_residence,occupation,language,about_me,detail_strings,events,unions,'
    'mugshot_urls,photos_updated_at,documents_updated_at,videos_updated_at,'
    'created_at,updated_at,created_by,creator,curator,managers,merged_into,'
    'merge_pending,merge_note,requested_merges,block_exists'
)

SIZE_PREF = ('original', 'large', 'medium', 'print', 'small', 'thumb', 'thumb2')
MONTHS = ('', 'JAN', 'FEB', 'MAR', 'APR', 'MAY', 'JUN', 'JUL', 'AUG', 'SEP', 'OCT', 'NOV', 'DEC')

EXTRA_SCHEMA = """
create table if not exists profile_meta (
  pid text primary key,
  gen integer,
  origin text not null,
  batched integer not null default 0,
  fetched integer not null default 0
);
create table if not exists union_meta (
  uid text primary key,
  batched integer not null default 0,
  fetched integer not null default 0
);
"""


def norm_id(val, prefix):
    """Normalize a Geni node reference (URL, 'profile-123', 'g6000...', or '123') -> '<prefix>-<id>'."""
    if not val:
        return None
    s = str(val).strip()
    if '/' in s:
        s = s.rstrip('/').rsplit('/', 1)[-1]
        s = s.split('?', 1)[0]
    if s.startswith(prefix + '-'):
        return s
    if re.fullmatch(r'g?\d+', s):
        return f'{prefix}-{s}'
    return None


def raw_num(node_id):
    """Strip 'profile-' or 'union-' prefix for batch ?ids=... queries."""
    if '-' in node_id:
        return node_id.split('-', 1)[1]
    return node_id


def parse_side_gens(val):
    s = str(val).strip().lower()
    if s in ('all', 'inf', 'unlimited'):
        return 10**9
    try:
        n = int(s)
    except ValueError:
        raise Die('config', f'--side-gens must be an integer or "all", got {val!r}')
    if n < 0:
        raise Die('config', f'--side-gens must be >= 0, got {n}')
    return n


def parse_token_input(text):
    """Extract access_token (and optional expires_in) from a raw token or auth_success#... URL."""
    s = text.strip()
    if not s:
        return None, None
    # Strip surrounding quotes if pasted
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        s = s[1:-1].strip()
    if '#' in s or '?' in s or 'access_token=' in s:
        u = urllib.parse.urlsplit(s)
        qs = urllib.parse.parse_qs(u.fragment or u.query or s)
        tok = (qs.get('access_token') or [None])[0]
        exp = (qs.get('expires_in') or [None])[0]
        return tok, (int(exp) if exp and exp.isdigit() else None)
    # Single-line token (ignore comments)
    for line in s.splitlines():
        line = line.strip()
        if line and not line.startswith('#'):
            return line, None
    return None, None


def safe_filename(url, fallback_name='file.bin', content_type=''):
    """Keep the server's own filename from the URL path, sanitized only for path separators."""
    path = urllib.parse.urlsplit(url).path
    name = urllib.parse.unquote(path.rsplit('/', 1)[-1]).strip()
    name = re.sub(r'[\x00-\x1f/\\]+', '_', name).strip('.')
    if not name:
        name = fallback_name
    if '.' not in name and content_type:
        ext_map = {
            'image/jpeg': '.jpg', 'image/jpg': '.jpg', 'image/png': '.png',
            'image/gif': '.gif', 'image/webp': '.webp', 'image/tiff': '.tif',
            'application/pdf': '.pdf', 'video/mp4': '.mp4', 'video/quicktime': '.mov',
        }
        ext = ext_map.get(content_type.split(';', 1)[0].strip().lower(), '')
        if ext:
            name += ext
    return name[:180]


def pick_best_url(sizes):
    """Select the highest-resolution URL from a Geni PhotoImageSizeMap / DocumentImageSizeMap."""
    if not isinstance(sizes, dict):
        return None, None
    for k in SIZE_PREF:
        v = sizes.get(k)
        if isinstance(v, str) and v.startswith(('http://', 'https://')):
            return k, v
    for k, v in sizes.items():
        if isinstance(v, str) and v.startswith(('http://', 'https://')):
            return k, v
    return None, None


def extract_edges(nodes):
    """Build parent/child/partner links from a Geni immediate-family or ancestors 'nodes' dict.

    Handles both documented/observed Geni edge shapes defensively:
      - union['partners'] / union['children'] arrays
      - node['edges'] as dict {target_id_or_url: {'rel': 'child'|'partner'}}
      - node['edges'] as list [{'rel': 'child'|'partner', 'union'|'profile': id_or_url}]
    Returns (profiles_set, unions_set, parents_of: dict[pid -> set[pid]]).
    """
    profiles = set()
    unions = set()
    union_partners = {}  # uid -> set(pid)
    union_children = {}  # uid -> set(pid)

    def add_rel(uid, pid, rel):
        if not uid or not pid:
            return
        unions.add(uid)
        profiles.add(pid)
        if rel == 'partner':
            union_partners.setdefault(uid, set()).add(pid)
        elif rel == 'child':
            union_children.setdefault(uid, set()).add(pid)

    for key, obj in nodes.items():
        if not isinstance(obj, dict):
            continue
        is_union = key.startswith('union-') or str(obj.get('id', '')).startswith('union-')
        is_prof = key.startswith('profile-') or str(obj.get('id', '')).startswith('profile-')
        if is_union:
            uid = norm_id(obj.get('id') or key, 'union')
            if not uid:
                continue
            unions.add(uid)
            for p in obj.get('partners') or []:
                add_rel(uid, norm_id(p, 'profile'), 'partner')
            for c in obj.get('children') or []:
                add_rel(uid, norm_id(c, 'profile'), 'child')
            edges = obj.get('edges')
            if isinstance(edges, dict):
                for target, info in edges.items():
                    rel = info.get('rel') if isinstance(info, dict) else None
                    add_rel(uid, norm_id(target, 'profile'), rel)
            elif isinstance(edges, list):
                for e in edges:
                    if isinstance(e, dict):
                        add_rel(uid, norm_id(e.get('profile') or e.get('id'), 'profile'), e.get('rel'))
        elif is_prof:
            pid = norm_id(obj.get('id') or key, 'profile')
            if not pid:
                continue
            profiles.add(pid)
            for u in obj.get('unions') or []:
                uid = norm_id(u, 'union')
                if uid:
                    unions.add(uid)
            edges = obj.get('edges')
            if isinstance(edges, dict):
                for target, info in edges.items():
                    rel = info.get('rel') if isinstance(info, dict) else None
                    add_rel(norm_id(target, 'union'), pid, rel)
            elif isinstance(edges, list):
                for e in edges:
                    if isinstance(e, dict):
                        add_rel(norm_id(e.get('union') or e.get('id'), 'union'), pid, e.get('rel'))

    parents_of = {}
    for uid, kids in union_children.items():
        pars = union_partners.get(uid, set())
        for kid in kids:
            parents_of.setdefault(kid, set()).update(pars)
    return profiles, unions, parents_of


class AuthStore:
    """Loads OAuth credentials from oauth.json or token.txt and rotates refresh tokens atomically."""

    def __init__(self, root, override_path=None):
        self.root = Path(root)
        self.override = Path(override_path) if override_path else None
        self.kind = None       # 'oauth' | 'token'
        self.path = None
        self.data = {}
        self._loaded = False

    def load(self):
        if self._loaded:
            return
        candidates = []
        if self.override:
            candidates.append(self.override)
        else:
            candidates.extend([self.root / 'oauth.json', self.root / 'token.txt'])
        for p in candidates:
            if p.exists():
                self.path = p
                text = p.read_text(encoding='utf-8').strip()
                if p.suffix == '.json' or text.startswith('{'):
                    try:
                        d = json.loads(text)
                    except json.JSONDecodeError as e:
                        raise Die('config', f'invalid JSON in {p}: {e}')
                    if not isinstance(d, dict) or not d.get('access_token'):
                        raise Die('config', f'{p} must be a JSON object containing "access_token"')
                    self.kind = 'oauth'
                    self.data = d
                else:
                    tok, exp = parse_token_input(text)
                    if not tok:
                        raise Die('config', f'no access_token found in {p}')
                    self.kind = 'token'
                    self.data = {'access_token': tok}
                    if exp:
                        self.data['expires_in'] = exp
                self._loaded = True
                return
        raise Die(
            'config',
            f'no OAuth credentials found ({self.root / "oauth.json"} or {self.root / "token.txt"}). '
            'Run: python3 geni.py auth --client-id YOUR_APP_KEY'
        )

    def can_refresh(self):
        self.load()
        return self.kind == 'oauth' and bool(self.data.get('refresh_token') and self.data.get('client_id'))

    def needs_refresh(self):
        if not self.can_refresh():
            return False
        exp = self.data.get('expires_at')
        return isinstance(exp, (int, float)) and time.time() >= exp - 120

    def access_token(self):
        self.load()
        return self.data['access_token']

    def save_oauth_atomic(self):
        tmp = self.path.with_name(self.path.name + '.tmp')
        payload = json.dumps(self.data, ensure_ascii=False, indent=2) + '\n'
        with open(tmp, 'w', encoding='utf-8') as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def refresh(self, run, base_url):
        """Exchange rotating refresh_token for a new access_token + refresh_token.

        CRITICAL (Geni OAuth docs): refresh tokens rotate on every use; presenting an old
        refresh token revokes all tokens for the app. Always persist atomically immediately.
        """
        if not self.can_refresh():
            raise Die('session', 'access token expired and no refresh_token is configured; update token.txt')
        form = {
            'grant_type': 'refresh_token',
            'refresh_token': self.data['refresh_token'],
            'client_id': self.data['client_id'],
        }
        body = urllib.parse.urlencode(form).encode('utf-8')
        extra = [
            ('Content-Type', 'application/x-www-form-urlencoded'),
            ('Content-Length', str(len(body))),
        ]
        if self.data.get('client_secret'):
            basic = base64.b64encode(
                f'{self.data["client_id"]}:{self.data["client_secret"]}'.encode('utf-8')
            ).decode('ascii')
            extra.append(('Authorization', f'Basic {basic}'))
        r = run.fetch(
            base_url + '/platform/oauth/request_token',
            what='oauth refresh_token',
            profile='json',
            extra=extra,
            method='POST',
            body=body,
        )
        if r is None or r.status != 200:
            raise Die('session', f'OAuth token refresh failed ({r.status if r else "network"}); re-run auth')
        try:
            j = json.loads(r.body.decode('utf-8'))
        except Exception as e:
            raise Anomaly(f'invalid JSON from refresh_token: {e}', r.body, base_url + '/platform/oauth/request_token')
        if not j.get('access_token'):
            raise Die('session', f'OAuth refresh returned no access_token: {j}')
        self.data['access_token'] = j['access_token']
        if j.get('refresh_token'):
            self.data['refresh_token'] = j['refresh_token']
        if j.get('expires_in'):
            self.data['expires_at'] = int(time.time()) + int(j['expires_in'])
        self.data['refreshed_at'] = core.now()
        self.save_oauth_atomic()
        run.log('oauth: access_token refreshed and rotated refresh_token saved atomically')


class Site(core.Site):
    NAME = 'geni'
    BASE = 'https://www.geni.com'
    HOSTS = (
        'www.geni.com',
        'media.geni.com',
        'photos.geni.com',
        'assets10.geni.com',
        'assets12.geni.com',
        'media1.geni.com',
        'media2.geni.com',
        'media3.geni.com',
        'media4.geni.com',
        'photos1.geni.com',
        'photos2.geni.com',
    )
    METHODS = ('GET', 'HEAD', 'POST')
    DELAY = (2.9, 3.1)
    COMMANDS = ('auth', 'expand')

    def __init__(self):
        self._auth = None
        self._schema_ready = False
        self._refreshing = False

    def add_args(self, ap):
        ap.add_argument('--root-profile', help='starting profile id (default: authenticated user /api/profile)')
        ap.add_argument('--side-gens', default='6',
                        help='enqueue 1-hop immediate-family for ancestors up to this generation, or "all" (default: 6)')
        ap.add_argument('--max-ancestor-gens', type=int, default=50,
                        help='hard generation ceiling for ancestor recursion (default: 50)')
        ap.add_argument('--batch-size', type=int, default=25,
                        help='IDs per batched /api/profile and /api/union request (default: 25)')
        ap.add_argument('--token-file', help='path to oauth.json or token.txt (default: auto-detect in package root)')
        ap.add_argument('--no-max-family', action='store_true', help='skip /api/user/max-family')
        ap.add_argument('--no-videos', action='store_true', help='save video metadata only; skip downloading video files')
        # auth command options
        ap.add_argument('--client-id', help='auth: Geni App Key (client_id)')
        ap.add_argument('--client-secret', help='auth: Geni App Secret (optional; only for server/PKCE code flow)')
        ap.add_argument('--redirect-uri', default='http://127.0.0.1:8765/callback',
                        help='auth --pkce: registered callback URL')
        ap.add_argument('--pkce', action='store_true',
                        help='auth: use Authorization Code + PKCE flow (gives 90-day rotating refresh_token -> oauth.json)')
        ap.add_argument('--token-url', help='auth: pasted redirect URL or raw access_token (non-interactive)')
        ap.add_argument('--code', help='auth --pkce: pasted authorization code or redirect URL')

    def order(self):
        return ['root', 'ancestors', 'max_family', 'side', 'plan_batches', 'profile_batch', 'union_batch',
                'media_list', 'media_file']

    def health_url(self):
        return self.BASE + '/robots.txt'

    def _ensure_schema(self, ledger):
        if not self._schema_ready:
            ledger.db.executescript(EXTRA_SCHEMA)
            self._schema_ready = True

    def _get_auth(self, run):
        if self._auth is None:
            self._auth = AuthStore(run.root, getattr(self.args, 'token_file', None))
        return self._auth

    # ---------------------------------------------------------------- SITE: response classification
    def classify(self, r):
        if r.status == 401:
            if self._auth is not None and not self._refreshing and self._auth.can_refresh():
                return None  # api_get() will rotate refresh_token and retry once
            return 'session'
        if r.status == 403:
            # Isolated API permission denials on private profiles / restricted endpoints return JSON
            # (not an Imperva/WAF HTML block). Let the item handler mark individual items 'denied'
            # instead of killing the whole crawl; HTML 403s still count toward --max-blocked.
            ct = (r.header('Content-Type') or '').lower()
            if 'json' in ct and r.url.startswith(self.BASE + '/api/'):
                return None
            return 'blocked'
        if r.status == 200:
            ct = (r.header('Content-Type') or '').lower()
            if 'html' in ct and r.url.startswith(self.BASE + '/api/'):
                low = r.body[:4096].lower()
                if b'incapsula' in low or b'_incapsula_resource' in low or b'request unsuccessful' in low:
                    return 'waf'
                if b'/login/in' in low or b'log in' in low:
                    return 'session'
        return super().classify(r)

    # ---------------------------------------------------------------- SITE: guarded API client helper
    def api_get(self, run, url, what='', retry_refresh=True):
        auth = self._get_auth(run)
        if auth.needs_refresh():
            self._refreshing = True
            try:
                auth.refresh(run, self.BASE)
            finally:
                self._refreshing = False
        tok = auth.access_token()
        r = run.fetch(url, what=what, profile='json', extra=[('Authorization', f'Bearer {tok}')])
        if r is None:
            return None, None
        if r.status == 401:
            if retry_refresh and auth.can_refresh():
                self._refreshing = True
                try:
                    auth.refresh(run, self.BASE)
                finally:
                    self._refreshing = False
                return self.api_get(run, url, what=what, retry_refresh=False)
            run.die('session', f'401 Unauthorized on {what}; refresh token.txt or re-run auth')
        self._respect_rate_limit(run, r)
        if r.status != 200:
            return r, None
        ct = (r.header('Content-Type') or '').lower()
        if 'json' not in ct and not r.body.lstrip().startswith((b'{', b'[')):
            raise Anomaly(f'expected JSON from API, got {ct!r}', r.body, url)
        try:
            data = json.loads(r.body.decode('utf-8'))
        except Exception as e:
            raise Anomaly(f'invalid JSON from API: {e}', r.body, url)
        if isinstance(data, dict) and 'error' in data and not any(
                k in data for k in ('id', 'results', 'nodes', 'focus', 'account_type')):
            err = data.get('error')
            emsg = err.get('message', str(err)) if isinstance(err, dict) else str(err)
            if 'token' in emsg.lower() or 'unauthorized' in emsg.lower():
                run.die('session', f'API token error: {emsg}')
            raise Anomaly(f'API error payload: {emsg}', r.body, url)
        return r, data

    def _respect_rate_limit(self, run, r):
        rem = r.header('X-API-Rate-Remaining')
        win = r.header('X-API-Rate-Window')
        if rem is not None and win is not None:
            try:
                rem_i = int(rem)
                win_f = float(win)
            except ValueError:
                return
            if rem_i <= 1 and win_f > 0 and run.a.delay_max > 0:
                pause = min(win_f + 0.5, 60.0)
                run.log(f'rate window nearly full (remaining={rem_i}, window={win_f}s); sleeping {pause:.1f}s')
                run.sleep(pause)

    # ---------------------------------------------------------------- SITE: auth helper command
    def cmd_auth(self, run):
        cid = self.args.client_id
        if not cid:
            raise Die('config', 'auth requires --client-id YOUR_APP_KEY (register at https://www.geni.com/platform/developer/apps)')
        if not self.args.pkce:
            auth_url = (
                f'{self.BASE}/platform/oauth/authorize?'
                + urllib.parse.urlencode({
                    'client_id': cid,
                    'response_type': 'token',
                    'display': 'desktop',
                })
            )
            pasted = self.args.token_url
            if not pasted:
                print('\n1. Open this URL in your browser (while logged into Geni) and click Allow:\n')
                print('   ' + auth_url + '\n')
                print('2. After redirect to .../auth_success#access_token=..., paste the full URL (or token) below:')
                pasted = input('> ').strip()
            tok, exp = parse_token_input(pasted)
            if not tok:
                raise Die('config', 'could not extract access_token from input')
            dest = Path(self.args.token_file) if self.args.token_file else (run.root / 'token.txt')
            tmp = dest.with_name(dest.name + '.tmp')
            tmp.write_text(tok + '\n', encoding='utf-8')
            os.chmod(tmp, 0o600)
            os.replace(tmp, dest)
            exp_note = f' (expires_in={exp}s)' if exp else ''
            run.log(f'auth: saved access_token to {dest} (0600){exp_note}. Next: ./preflight.sh')
            return

        # PKCE + Authorization Code flow -> oauth.json with rotating 90-day refresh_token
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode('ascii')).digest()).rstrip(b'=').decode('ascii')
        state = secrets.token_urlsafe(16)
        redir = self.args.redirect_uri
        auth_url = (
            f'{self.BASE}/platform/oauth/authorize?'
            + urllib.parse.urlencode({
                'client_id': cid,
                'redirect_uri': redir,
                'response_type': 'code',
                'code_challenge': challenge,
                'code_challenge_method': 'S256',
                'state': state,
            })
        )
        raw_code = self.args.code
        if not raw_code:
            print('\n1. Make sure your Geni app has this exact Callback URL registered:')
            print('   ' + redir + '\n')
            print('2. Open this URL in your browser and click Allow:\n')
            print('   ' + auth_url + '\n')
            print('3. Your browser will redirect to the callback URL (connection refused is normal).')
            print('   Paste the full redirected URL (or just the ?code= value) below:')
            raw_code = input('> ').strip()
        code = raw_code
        if '?' in raw_code or 'code=' in raw_code:
            u = urllib.parse.urlsplit(raw_code)
            qs = urllib.parse.parse_qs(u.query or raw_code)
            code = (qs.get('code') or [''])[0]
        if not code:
            raise Die('config', 'no authorization code found in input')
        form = {
            'grant_type': 'authorization_code',
            'client_id': cid,
            'redirect_uri': redir,
            'code': code,
            'code_verifier': verifier,
        }
        body = urllib.parse.urlencode(form).encode('utf-8')
        extra = [
            ('Content-Type', 'application/x-www-form-urlencoded'),
            ('Content-Length', str(len(body))),
        ]
        if self.args.client_secret:
            basic = base64.b64encode(f'{cid}:{self.args.client_secret}'.encode('utf-8')).decode('ascii')
            extra.append(('Authorization', f'Basic {basic}'))
        r = run.fetch(
            self.BASE + '/platform/oauth/request_token',
            what='oauth authorization_code exchange',
            profile='json',
            extra=extra,
            method='POST',
            body=body,
        )
        if r is None or r.status != 200:
            raise Die('config', f'code exchange failed ({r.status if r else "network"}): {r.text()[:300] if r else ""}')
        j = json.loads(r.body.decode('utf-8'))
        if not j.get('access_token'):
            raise Die('config', f'code exchange returned no access_token: {j}')
        dest = Path(self.args.token_file) if self.args.token_file else (run.root / 'oauth.json')
        store = AuthStore(run.root, dest)
        store.path = dest
        store.kind = 'oauth'
        store.data = {
            'client_id': cid,
            'redirect_uri': redir,
            'access_token': j['access_token'],
            'refresh_token': j.get('refresh_token'),
            'expires_at': int(time.time()) + int(j['expires_in']) if j.get('expires_in') else None,
            'saved_at': core.now(),
        }
        if self.args.client_secret:
            store.data['client_secret'] = self.args.client_secret
        store.save_oauth_atomic()
        run.log(f'auth: saved PKCE OAuth credentials to {dest} (0600, refresh_token={"yes" if j.get("refresh_token") else "no"}). Next: ./preflight.sh')

    # ---------------------------------------------------------------- SITE: expand command (Decision #1)
    def cmd_expand(self, run):
        self._ensure_schema(run.ledger)
        side_gens = parse_side_gens(self.args.side_gens)
        rows = run.ledger.db.execute(
            'select pid, gen from profile_meta where gen is not null and gen <= ? order by gen, pid',
            (side_gens,),
        ).fetchall()
        added = 0
        for row in rows:
            pid, gen = row['pid'], row['gen']
            url = f'{self.BASE}/api/{pid}/immediate-family?only_ids=true'
            if run.ledger.add(f'side:{pid}', 'side', url=url, seq=gen, parent='expand', data={'pid': pid, 'gen': gen}):
                added += 1
        if added:
            self._queue_plan_batches(run)
        run.ledger.meta('side_gens', str(side_gens))
        run.log(f'expand (--side-gens {self.args.side_gens}): {added} new ancestor immediate-family items queued '
                f'(out of {len(rows)} known ancestors <= gen {side_gens}). Run ./run.sh to fetch.')

    # ---------------------------------------------------------------- SITE: preflight
    def preflight(self, run, check):
        self._ensure_schema(run.ledger)
        auth = self._get_auth(run)
        auth.load()
        check(True, f'credentials loaded from {auth.path.name} ({auth.kind}, refresh={"yes" if auth.can_refresh() else "no"})')

        # 1. /api/user
        r, u = self.api_get(run, f'{self.BASE}/api/user', 'api/user')
        if not check(r is not None and r.status == 200 and isinstance(u, dict),
                     f'/api/user answers 200 JSON ({r.status if r else "no answer"})'):
            return
        rl = r.header('X-API-Rate-Limit', '?')
        rw = r.header('X-API-Rate-Window', '?')
        run.log(f'    account_type={u.get("account_type", "?")}  rate_limit={rl}/{rw}s')

        # 2. Root profile
        if self.args.root_profile:
            root_pid = norm_id(self.args.root_profile, 'profile')
            check(root_pid is not None, f'valid --root-profile ({self.args.root_profile})')
            if not root_pid:
                return
            prof_url = f'{self.BASE}/api/{root_pid}?fields={PROFILE_FIELDS}&only_ids=true'
        else:
            prof_url = f'{self.BASE}/api/profile?fields={PROFILE_FIELDS}&only_ids=true'
        r, p = self.api_get(run, prof_url, 'root profile')
        if not check(r is not None and r.status == 200 and isinstance(p, dict) and p.get('id'),
                     f'root profile answers 200 with id ({r.status if r else "no answer"})'):
            return
        root_pid = norm_id(p['id'], 'profile')
        run.log(f'    root={root_pid}  unions={len(p.get("unions") or [])}  '
                f'big_tree={p.get("big_tree")}  has_mugshot={bool(p.get("mugshot_urls"))}')

        # 3. Ancestors (or immediate-family fallback check)
        r_anc, anc = self.api_get(run, f'{self.BASE}/api/{root_pid}/ancestors?generations=2&only_ids=true', 'ancestors probe')
        anc_ok = r_anc is not None and r_anc.status == 200 and isinstance(anc, dict) and isinstance(anc.get('nodes'), dict)
        if anc_ok:
            profs, unions, _ = extract_edges(anc['nodes'])
            check(True, f'/ancestors?generations=2 works ({len(profs)} profiles, {len(unions)} unions)')
        elif r_anc is not None and r_anc.status == 403:
            run.log('    [info] /ancestors returned 403; testing /immediate-family upward fallback')
            r_im, im = self.api_get(run, f'{self.BASE}/api/{root_pid}/immediate-family?only_ids=true', 'immediate-family probe')
            im_ok = r_im is not None and r_im.status == 200 and isinstance(im, dict) and isinstance(im.get('nodes'), dict)
            check(im_ok, f'/immediate-family fallback works ({r_im.status if r_im else "no answer"})')
        else:
            check(False, f'/ancestors failed unexpectedly ({r_anc.status if r_anc else "no answer"})')

        # 4. Max Family (unless --no-max-family)
        if not self.args.no_max_family:
            r_mf, mf = self.api_get(run, f'{self.BASE}/api/user/max-family?page=1&per_page=5&fields=id', 'max-family probe')
            check(r_mf is not None and r_mf.status == 200 and isinstance(mf, dict) and isinstance(mf.get('results'), list),
                  f'/user/max-family answers 200 with results ({len(mf.get("results", [])) if isinstance(mf, dict) else "?"})')

        # 5. Optional media HEAD check if root has mugshot
        _, murl = pick_best_url(p.get('mugshot_urls'))
        if murl:
            mhost = (urllib.parse.urlsplit(murl).hostname or '').lower()
            if check(mhost in {h.lower() for h in self.HOSTS}, f'media host {mhost} is in HOSTS allow-list'):
                h = run.fetch(murl, 'mugshot HEAD', profile='file', method='HEAD')
                check(h is not None and h.status == 200, f'media HEAD answers 200 ({h.status if h else "no answer"})')
                if h is not None:
                    run.log(f'    media: {h.header("Content-Length")} B, ranges={h.header("Accept-Ranges")}, type={h.header("Content-Type")}')

    # ---------------------------------------------------------------- SITE: ledger helpers
    def _record_profile(self, run, pid, gen=None, origin='side'):
        if not pid:
            return
        row = run.ledger.db.execute('select gen, origin from profile_meta where pid=?', (pid,)).fetchone()
        if row is None:
            run.ledger.db.execute(
                'insert into profile_meta (pid, gen, origin, batched, fetched) values (?,?,?,0,0)',
                (pid, gen, origin),
            )
            run.ledger.db.commit()
            return True
        # Keep the smallest non-null generation distance
        old_gen = row['gen']
        if gen is not None and (old_gen is None or gen < old_gen):
            new_origin = 'ancestor' if origin == 'ancestor' else row['origin']
            run.ledger.db.execute('update profile_meta set gen=?, origin=? where pid=?', (gen, new_origin, pid))
            run.ledger.db.commit()
        return False

    def _record_union(self, run, uid):
        if not uid:
            return False
        cur = run.ledger.db.execute('insert or ignore into union_meta (uid, batched, fetched) values (?,0,0)', (uid,))
        run.ledger.db.commit()
        return cur.rowcount == 1

    def _queue_plan_batches(self, run):
        row = run.ledger.get('plan_batches')
        if row is None:
            run.ledger.add('plan_batches', 'plan_batches', seq=0)
        elif row['status'] != 'todo':
            run.ledger.set('plan_batches', status='todo', tries=0, note=None)

    # ---------------------------------------------------------------- SITE: seed (zero network)
    def seed(self, run):
        self._ensure_schema(run.ledger)
        side_gens = parse_side_gens(self.args.side_gens)
        run.ledger.meta('side_gens', str(side_gens))
        if self.args.root_profile:
            root_pid = norm_id(self.args.root_profile, 'profile')
            if not root_pid:
                raise Die('config', f'invalid --root-profile {self.args.root_profile!r}')
            self._seed_from_root(run, root_pid)
        else:
            run.ledger.add(
                'root', 'root',
                url=f'{self.BASE}/api/profile?fields=id,unions&only_ids=true',
                seq=0,
            )
        if not self.args.no_max_family:
            run.ledger.add(
                'max_family:1', 'max_family',
                url=f'{self.BASE}/api/user/max-family?page=1&per_page=50&fields=id,unions&only_ids=true',
                seq=1, data={'page': 1},
            )
        self._queue_plan_batches(run)

    def _seed_from_root(self, run, root_pid):
        run.ledger.meta('root_profile', root_pid)
        self._record_profile(run, root_pid, gen=0, origin='root')
        run.ledger.add(
            f'anc:{root_pid}', 'ancestors',
            url=f'{self.BASE}/api/{root_pid}/ancestors?generations=20&only_ids=true',
            seq=0, data={'pid': root_pid, 'gen': 0},
        )

    # ---------------------------------------------------------------- SITE: process dispatch
    def process(self, run, item):
        self._ensure_schema(run.ledger)
        k = item['kind']
        handlers = {
            'root': self.do_root,
            'ancestors': self.do_ancestors,
            'max_family': self.do_max_family,
            'side': self.do_side,
            'plan_batches': self.do_plan_batches,
            'profile_batch': self.do_profile_batch,
            'union_batch': self.do_union_batch,
            'media_list': self.do_media_list,
            'media_file': self.do_media_file,
        }
        fn = handlers.get(k)
        if fn is None:
            raise Anomaly(f'unknown item kind {k!r}')
        return fn(run, item)

    def do_root(self, run, item):
        r, p = self.api_get(run, item['url'], 'discover root profile')
        if r is None:
            return run.bump(item['id'], 'network failure')
        if r.status != 200:
            return run.bump(item['id'], f'HTTP {r.status}', r.status)
        if not isinstance(p, dict) or not p.get('id'):
            raise Anomaly('root /api/profile response missing id', r.body, item['url'])
        root_pid = norm_id(p['id'], 'profile')
        if not root_pid:
            raise Anomaly(f'unrecognised root profile id {p.get("id")!r}', r.body, item['url'])
        self._seed_from_root(run, root_pid)
        for u in p.get('unions') or []:
            self._record_union(run, norm_id(u, 'union'))
        self._queue_plan_batches(run)
        run.ledger.set(item['id'], status='done', http=200, note=root_pid)
        run.log(f'root profile: {root_pid}')

    # ---------------------------------------------------------------- SITE: ancestors
    def do_ancestors(self, run, item):
        d = run.ledger.data(item)
        pid, base_gen = d['pid'], int(d['gen'])
        fallback = run.ledger.meta('ancestors_fallback') == '1'
        url = f'{self.BASE}/api/{pid}/immediate-family?only_ids=true' if fallback else item['url']
        r, j = self.api_get(run, url, item['id'])
        if r is None:
            return run.bump(item['id'], 'network failure')
        if r.status == 403 and not fallback:
            run.log(f'ancestors {pid}: 403 on /ancestors; switching permanently to /immediate-family upward walk')
            run.ledger.meta('ancestors_fallback', '1')
            fallback = True
            url = f'{self.BASE}/api/{pid}/immediate-family?only_ids=true'
            r, j = self.api_get(run, url, item['id'] + ' (fallback)')
            if r is None:
                return run.bump(item['id'], 'network failure on immediate-family fallback')
        if r.status == 403:
            return run.ledger.set(item['id'], status='denied', http=403, note='private/forbidden')
        if r.status == 404:
            return run.ledger.set(item['id'], status='missing', http=404)
        if r.status != 200:
            return run.bump(item['id'], f'HTTP {r.status}', r.status)
        if not isinstance(j, dict) or not isinstance(j.get('nodes'), dict):
            raise Anomaly('ancestors/immediate-family response missing nodes dict', r.body, url)

        raw_sub = 'immediate' if fallback else 'ancestors'
        run.save_raw(run.root / 'raw' / raw_sub / f'{pid}_g{base_gen}.json', r.body)
        profs, unions, parents_of = extract_edges(j['nodes'])

        # Upward BFS inside the returned subgraph to compute exact ancestor generation distance
        gen_map = {pid: base_gen}
        queue = [pid]
        while queue:
            cur = queue.pop(0)
            cg = gen_map[cur]
            for par in parents_of.get(cur, ()):
                if par not in gen_map or cg + 1 < gen_map[par]:
                    gen_map[par] = cg + 1
                    queue.append(par)

        side_gens = parse_side_gens(run.ledger.meta('side_gens') or self.args.side_gens)
        new_p = 0
        for apid, agen in gen_map.items():
            if self._record_profile(run, apid, gen=agen, origin='root' if agen == 0 else 'ancestor'):
                new_p += 1
            if agen <= side_gens:
                surl = f'{self.BASE}/api/{apid}/immediate-family?only_ids=true'
                run.ledger.add(f'side:{apid}', 'side', url=surl, seq=agen, parent=item['id'],
                               data={'pid': apid, 'gen': agen})
        # Also record any other profiles present in a genuine /ancestors response (not fallback siblings)
        if not fallback:
            for p_other in profs:
                if p_other not in gen_map:
                    if self._record_profile(run, p_other, gen=None, origin='ancestor'):
                        new_p += 1
        new_u = sum(1 for u in unions if self._record_union(run, u))

        # Recurse upward from frontier nodes at the top of this slice
        queued_next = 0
        max_gens = self.args.max_ancestor_gens
        for apid, agen in sorted(gen_map.items(), key=lambda kv: (kv[1], kv[0])):
            if apid == pid or agen >= max_gens:
                continue
            has_parents_here = bool(parents_of.get(apid))
            at_slice_edge = (fallback and agen == base_gen + 1) or (not fallback and not has_parents_here and agen >= base_gen + 19)
            if at_slice_edge:
                next_id = f'anc:{apid}'
                next_url = f'{self.BASE}/api/{apid}/ancestors?generations=20&only_ids=true'
                if run.ledger.add(next_id, 'ancestors', url=next_url, seq=agen, parent=item['id'],
                                  data={'pid': apid, 'gen': agen}):
                    queued_next += 1

        if new_p or new_u:
            self._queue_plan_batches(run)
        run.ledger.set(item['id'], status='done', http=200,
                       note=f'{len(gen_map)} ancestors (+{new_p} new), {len(unions)} unions, +{queued_next} frontier')
        run.log(f'ancestors {pid} (gen {base_gen}): {len(gen_map)} ancestors (+{new_p} new), +{queued_next} frontier')

    # ---------------------------------------------------------------- SITE: max_family
    def do_max_family(self, run, item):
        d = run.ledger.data(item)
        page = int(d['page'])
        r, j = self.api_get(run, item['url'], item['id'])
        if r is None:
            return run.bump(item['id'], 'network failure')
        if r.status == 403:
            return run.ledger.set(item['id'], status='denied', http=403, note='max-family forbidden')
        if r.status != 200:
            return run.bump(item['id'], f'HTTP {r.status}', r.status)
        if isinstance(j, dict) and isinstance(j.get('results'), list):
            results = j['results']
        elif isinstance(j, dict) and j.get('id'):
            results = [j]
        elif isinstance(j, dict) and not j:
            results = []
        else:
            raise Anomaly('max-family response missing results list', r.body, item['url'])

        run.save_raw(run.root / 'raw' / 'max_family' / f'page_{page:04d}.json', r.body)
        new_p = new_u = 0
        for p in results:
            if not isinstance(p, dict):
                continue
            pid = norm_id(p.get('id'), 'profile')
            if pid and self._record_profile(run, pid, gen=None, origin='max_family'):
                new_p += 1
            for u in p.get('unions') or []:
                uid = norm_id(u, 'union')
                if uid and self._record_union(run, uid):
                    new_u += 1
        if new_p or new_u:
            self._queue_plan_batches(run)
        nxt = j.get('next_page')
        if nxt and results:
            # Always keep our clean fields + only_ids query params on pagination
            next_url = f'{self.BASE}/api/user/max-family?page={page + 1}&per_page=50&fields=id,unions&only_ids=true'
            run.ledger.add(f'max_family:{page + 1}', 'max_family', url=next_url, seq=page + 1,
                           parent=item['id'], data={'page': page + 1})
        run.ledger.set(item['id'], status='done', http=200, note=f'{len(results)} profiles (+{new_p} new)')
        run.log(f'max_family page {page}: {len(results)} profiles (+{new_p} new)')

    # ---------------------------------------------------------------- SITE: side (1-hop immediate-family)
    def do_side(self, run, item):
        d = run.ledger.data(item)
        pid = d['pid']
        # Reuse already-captured raw/immediate JSON (e.g. from /ancestors fallback walk) -> 0 API calls
        imm_dir = run.root / 'raw' / 'immediate'
        cached = None
        if imm_dir.exists():
            exact = imm_dir / f'{pid}.json'
            if exact.exists():
                cached = exact
            else:
                matches = sorted(imm_dir.glob(f'{pid}_g*.json'))
                if matches:
                    cached = matches[0]
        if cached is not None:
            j = json.loads(cached.read_text(encoding='utf-8'))
            if not isinstance(j, dict) or not isinstance(j.get('nodes'), dict):
                raise Anomaly(f'cached {cached.name} missing nodes dict', cached.read_bytes(), item['url'])
            profs, unions, _ = extract_edges(j['nodes'])
            new_p = sum(1 for p in profs if self._record_profile(run, p, gen=None, origin='side'))
            new_u = sum(1 for u in unions if self._record_union(run, u))
            if new_p or new_u:
                self._queue_plan_batches(run)
            run.ledger.set(item['id'], status='done', http=200,
                           note=f'cached {cached.name}: {len(profs)} profiles (+{new_p} new), {len(unions)} unions')
            run.log(f'side {pid} (cached): {len(profs)} profiles (+{new_p} new)')
            return

        r, j = self.api_get(run, item['url'], item['id'])
        if r is None:
            return run.bump(item['id'], 'network failure')
        if r.status == 403:
            return run.ledger.set(item['id'], status='denied', http=403, note='private/forbidden')
        if r.status == 404:
            return run.ledger.set(item['id'], status='missing', http=404)
        if r.status != 200:
            return run.bump(item['id'], f'HTTP {r.status}', r.status)
        if not isinstance(j, dict) or not isinstance(j.get('nodes'), dict):
            raise Anomaly('immediate-family response missing nodes dict', r.body, item['url'])

        run.save_raw(run.root / 'raw' / 'immediate' / f'{pid}.json', r.body)
        profs, unions, _ = extract_edges(j['nodes'])
        new_p = sum(1 for p in profs if self._record_profile(run, p, gen=None, origin='side'))
        new_u = sum(1 for u in unions if self._record_union(run, u))
        if new_p or new_u:
            self._queue_plan_batches(run)
        run.ledger.set(item['id'], status='done', http=200, note=f'{len(profs)} profiles (+{new_p} new), {len(unions)} unions')
        run.log(f'side {pid}: {len(profs)} profiles (+{new_p} new)')

    # ---------------------------------------------------------------- SITE: plan_batches (offline)
    def do_plan_batches(self, run, item):
        bs = max(1, int(self.args.batch_size))
        pids = [r['pid'] for r in run.ledger.db.execute(
            'select pid from profile_meta where batched=0 order by coalesce(gen, 999999), pid').fetchall()]
        uids = [r['uid'] for r in run.ledger.db.execute(
            'select uid from union_meta where batched=0 order by uid').fetchall()]

        pseq = int(run.ledger.meta('next_pbatch_seq') or 0)
        for i in range(0, len(pids), bs):
            chunk = pids[i:i + bs]
            pseq += 1
            ids_csv = ','.join(raw_num(x) for x in chunk)
            url = f'{self.BASE}/api/profile?ids={ids_csv}&fields={PROFILE_FIELDS}&only_ids=true'
            run.ledger.add(f'pbatch:{pseq:05d}', 'profile_batch', url=url, seq=pseq, data={'ids': chunk})
            run.ledger.db.executemany('update profile_meta set batched=1 where pid=?', [(x,) for x in chunk])
        run.ledger.meta('next_pbatch_seq', str(pseq))

        useq = int(run.ledger.meta('next_ubatch_seq') or 0)
        for i in range(0, len(uids), bs):
            chunk = uids[i:i + bs]
            useq += 1
            ids_csv = ','.join(raw_num(x) for x in chunk)
            url = f'{self.BASE}/api/union?ids={ids_csv}&only_ids=true'
            run.ledger.add(f'ubatch:{useq:05d}', 'union_batch', url=url, seq=useq, data={'ids': chunk})
            run.ledger.db.executemany('update union_meta set batched=1 where uid=?', [(x,) for x in chunk])
        run.ledger.meta('next_ubatch_seq', str(useq))
        run.ledger.db.commit()

        run.ledger.set(item['id'], status='done', note=f'batched {len(pids)} profiles, {len(uids)} unions')
        run.log(f'plan_batches: queued {len(pids)} profiles and {len(uids)} unions (batch_size={bs})')

    # ---------------------------------------------------------------- SITE: profile_batch
    def do_profile_batch(self, run, item):
        d = run.ledger.data(item)
        ids = d['ids']
        r, j = self.api_get(run, item['url'], item['id'])
        if r is None:
            return run.bump(item['id'], 'network failure')
        if r.status in (403, 404):
            if len(ids) > 1:
                return self._split_batch(run, item, 'profile_batch', 'profile', ids, r.status)
            st = 'denied' if r.status == 403 else 'missing'
            return run.ledger.set(item['id'], status=st, http=r.status, note=f'{ids[0]} {st}')
        if r.status != 200:
            return run.bump(item['id'], f'HTTP {r.status}', r.status)

        if isinstance(j, dict) and isinstance(j.get('results'), list):
            profs = j['results']
        elif isinstance(j, dict) and j.get('id'):
            profs = [j]
        else:
            raise Anomaly('profile_batch response neither results list nor profile object', r.body, item['url'])

        new_p = new_u = media_q = 0
        seen = set()
        for p in profs:
            if not isinstance(p, dict) or not p.get('id'):
                continue
            pid = norm_id(p['id'], 'profile')
            if not pid:
                continue
            seen.add(pid)
            raw_bytes = json.dumps(p, ensure_ascii=False, indent=1, sort_keys=True).encode('utf-8')
            run.save_raw(run.root / 'raw' / 'profiles' / f'{pid}.json', raw_bytes)
            run.ledger.db.execute('update profile_meta set fetched=1 where pid=?', (pid,))

            # Follow merged_into pointer so graph has no dangling merged target
            merged = norm_id(p.get('merged_into'), 'profile')
            if merged and self._record_profile(run, merged, gen=None, origin='merged_target'):
                new_p += 1
            for u in p.get('unions') or []:
                uid = norm_id(u, 'union')
                if uid and self._record_union(run, uid):
                    new_u += 1

            # Mugshot
            size_k, murl = pick_best_url(p.get('mugshot_urls'))
            if murl:
                media_q += self._enqueue_media_file(run, 'mugshots', pid, murl, parent=item['id'],
                                                    meta={'pid': pid, 'size_key': size_k})

            # Sparse media list checks (only when *_updated_at is present!)
            for mtype, ts_key in (('photos', 'photos_updated_at'),
                                  ('documents', 'documents_updated_at'),
                                  ('videos', 'videos_updated_at')):
                if p.get(ts_key):
                    ml_url = f'{self.BASE}/api/{pid}/{mtype}?page=1&per_page=50'
                    if run.ledger.add(f'mlist:{mtype}:{pid}:1', 'media_list', url=ml_url, parent=item['id'],
                                      data={'mtype': mtype, 'pid': pid, 'page': 1}):
                        media_q += 1
        run.ledger.db.commit()

        # If Geni silently omitted some IDs from a multi-ID batch (e.g. private/deleted), probe individually
        omitted = [x for x in ids if x not in seen]
        if omitted and len(ids) > 1:
            self._split_batch(run, item, 'profile_batch', 'profile', omitted, 200, mark_parent=False)
        elif omitted and len(ids) == 1:
            return run.ledger.set(item['id'], status='missing', http=200, note=f'{ids[0]} omitted by API')

        if new_p or new_u:
            self._queue_plan_batches(run)
        run.ledger.set(item['id'], status='done', http=200,
                       note=f'{len(seen)}/{len(ids)} profiles, +{new_u} unions, +{media_q} media')
        run.log(f'{item["id"]}: {len(seen)}/{len(ids)} profiles saved (+{media_q} media items)')

    # ---------------------------------------------------------------- SITE: union_batch
    def do_union_batch(self, run, item):
        d = run.ledger.data(item)
        ids = d['ids']
        r, j = self.api_get(run, item['url'], item['id'])
        if r is None:
            return run.bump(item['id'], 'network failure')
        if r.status in (403, 404):
            if len(ids) > 1:
                return self._split_batch(run, item, 'union_batch', 'union', ids, r.status)
            st = 'denied' if r.status == 403 else 'missing'
            return run.ledger.set(item['id'], status=st, http=r.status, note=f'{ids[0]} {st}')
        if r.status != 200:
            return run.bump(item['id'], f'HTTP {r.status}', r.status)

        if isinstance(j, dict) and isinstance(j.get('results'), list):
            unions = j['results']
        elif isinstance(j, dict) and j.get('id'):
            unions = [j]
        else:
            raise Anomaly('union_batch response neither results list nor union object', r.body, item['url'])

        seen = set()
        for u in unions:
            if not isinstance(u, dict) or not u.get('id'):
                continue
            uid = norm_id(u['id'], 'union')
            if not uid:
                continue
            seen.add(uid)
            raw_bytes = json.dumps(u, ensure_ascii=False, indent=1, sort_keys=True).encode('utf-8')
            run.save_raw(run.root / 'raw' / 'unions' / f'{uid}.json', raw_bytes)
            run.ledger.db.execute('update union_meta set fetched=1 where uid=?', (uid,))
        run.ledger.db.commit()

        omitted = [x for x in ids if x not in seen]
        if omitted and len(ids) > 1:
            self._split_batch(run, item, 'union_batch', 'union', omitted, 200, mark_parent=False)
        elif omitted and len(ids) == 1:
            return run.ledger.set(item['id'], status='missing', http=200, note=f'{ids[0]} omitted by API')

        run.ledger.set(item['id'], status='done', http=200, note=f'{len(seen)}/{len(ids)} unions')
        run.log(f'{item["id"]}: {len(seen)}/{len(ids)} unions saved')

    def _split_batch(self, run, item, kind, endpoint, ids, http_status, mark_parent=True):
        """Split a failed or partially-omitted batch into single-ID items so one 403/404 doesn't block the rest."""
        for single in ids:
            if endpoint == 'profile':
                url = f'{self.BASE}/api/{single}?fields={PROFILE_FIELDS}&only_ids=true'
            else:
                url = f'{self.BASE}/api/{single}?only_ids=true'
            run.ledger.add(f'{kind}:single:{single}', kind, url=url, seq=(item['seq'] or 0),
                           parent=item['id'], data={'ids': [single]})
        if mark_parent:
            run.ledger.set(item['id'], status='skipped', http=http_status,
                           note=f'split {len(ids)} ids into singles after HTTP {http_status}')
        run.log(f'{item["id"]}: split {len(ids)} ids into individual requests (HTTP {http_status})')

    # ---------------------------------------------------------------- SITE: media_list
    def do_media_list(self, run, item):
        d = run.ledger.data(item)
        mtype, pid, page = d['mtype'], d['pid'], int(d['page'])
        r, j = self.api_get(run, item['url'], item['id'])
        if r is None:
            return run.bump(item['id'], 'network failure')
        if r.status == 403:
            return run.ledger.set(item['id'], status='denied', http=403, note='media list forbidden')
        if r.status == 404:
            return run.ledger.set(item['id'], status='missing', http=404)
        if r.status != 200:
            return run.bump(item['id'], f'HTTP {r.status}', r.status)
        # Geni unwraps 1-element collections (returns the single photo/doc/video object directly instead of {"results": [...]})
        if isinstance(j, dict) and isinstance(j.get('results'), list):
            results = j['results']
        elif isinstance(j, dict) and j.get('id'):
            results = [j]
        elif isinstance(j, dict) and not j:
            results = []
        else:
            raise Anomaly(f'{mtype} list response missing results list', r.body, item['url'])

        run.save_raw(run.root / 'raw' / 'media_lists' / mtype / f'{pid}_p{page:03d}.json', r.body)
        queued = 0
        for obj in results:
            if not isinstance(obj, dict) or not obj.get('id'):
                continue
            mid = str(obj['id'])
            raw_bytes = json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=True).encode('utf-8')
            run.save_raw(run.root / 'raw' / 'media_meta' / mtype / f'{mid}.json', raw_bytes)
            if mtype == 'videos' and self.args.no_videos:
                continue
            size_k, furl = pick_best_url(obj.get('sizes'))
            if not furl and mtype == 'videos':
                for vk in ('video_url', 'download_url', 'source_url'):
                    v = obj.get(vk)
                    if isinstance(v, str) and v.startswith(('http://', 'https://')):
                        furl, size_k = v, vk
                        break
            if not furl and mtype == 'documents':
                su = obj.get('source_url')
                if isinstance(su, str) and su.startswith(('http://', 'https://')):
                    furl, size_k = su, 'source_url'
            if furl:
                queued += self._enqueue_media_file(
                    run, mtype, mid, furl, parent=item['id'],
                    meta={'mid': mid, 'pid': pid, 'size_key': size_k,
                          'content_type': obj.get('content_type') or '',
                          'title': obj.get('title') or ''},
                )
        if j.get('next_page') and results:
            nxt_url = f'{self.BASE}/api/{pid}/{mtype}?page={page + 1}&per_page=50'
            run.ledger.add(f'mlist:{mtype}:{pid}:{page + 1}', 'media_list', url=nxt_url,
                           parent=item['id'], data={'mtype': mtype, 'pid': pid, 'page': page + 1})
        run.ledger.set(item['id'], status='done', http=200, note=f'{len(results)} items (+{queued} files)')
        run.log(f'media_list {mtype} {pid} p{page}: {len(results)} items (+{queued} new files)')

    def _enqueue_media_file(self, run, mtype, mid, url, parent, meta):
        host = (urllib.parse.urlsplit(url).hostname or '').lower()
        allowed = {h.lower() for h in self.HOSTS}
        item_id = f'mfile:{mtype}:{mid}'
        if host not in allowed:
            # New geni.com CDN subdomain? Fail closed via Anomaly so user can add it to HOSTS.
            if host.endswith('.geni.com') or host == 'geni.com':
                raise Anomaly(f'unlisted Geni media host {host!r} (add to HOSTS in geni.py)', url.encode(), url)
            # External third-party link (e.g. a document's source_url on an archive website): skip cleanly.
            if run.ledger.add(item_id, 'media_file', url=url, parent=parent,
                              data={**meta, 'mtype': mtype, 'mid': mid}):
                run.ledger.set(item_id, status='skipped', note=f'external host {host}')
            return 0
        added = run.ledger.add(item_id, 'media_file', url=url, parent=parent,
                               data={**meta, 'mtype': mtype, 'mid': mid})
        return 1 if added else 0

    # ---------------------------------------------------------------- SITE: media_file
    def do_media_file(self, run, item):
        d = run.ledger.data(item)
        mtype, mid = d['mtype'], d['mid']
        srv_name = safe_filename(item['url'], fallback_name=f'{mid}.bin', content_type=d.get('content_type', ''))
        dest = run.root / 'out' / 'media' / mtype / f'{mid}__{srv_name}'
        ok, info = run.download(item['url'], dest, what=f'{mtype}/{mid}')
        if ok:
            sha = run.finish_file(dest, info.get('last_modified'))
            run.ledger.set(
                item['id'], status='done', size=info['size'], sha256=sha,
                path=str(dest.relative_to(run.root)), http=200,
                data={**d, 'last_modified': info.get('last_modified')},
            )
            run.log(f'media {mtype}/{dest.name}: {core.human(info["size"])}')
        elif info == '404':
            run.ledger.set(item['id'], status='missing', http=404)
        elif info == 'HTTP 403':
            run.ledger.set(item['id'], status='denied', http=403)
        else:
            run.bump(item['id'], info)

    # ---------------------------------------------------------------- SITE: status_extra
    def status_extra(self, ledger):
        self._ensure_schema(ledger)
        p_tot = ledger.db.execute('select count(*) from profile_meta').fetchone()[0]
        p_got = ledger.db.execute('select count(*) from profile_meta where fetched=1').fetchone()[0]
        p_anc = ledger.db.execute('select count(*) from profile_meta where gen is not null').fetchone()[0]
        u_tot = ledger.db.execute('select count(*) from union_meta').fetchone()[0]
        u_got = ledger.db.execute('select count(*) from union_meta where fetched=1').fetchone()[0]
        return [
            f'graph: root={ledger.meta("root_profile") or "?"}  side_gens={ledger.meta("side_gens") or "?"}  '
            f'profiles {p_got}/{p_tot} ({p_anc} direct ancestors)  unions {u_got}/{u_tot}',
        ]

    # ---------------------------------------------------------------- SITE: verify (G1-G5)
    def verify(self, run, gate):
        self._ensure_schema(run.ledger)
        db = run.ledger.db

        # G2: every discovered profile either saved in raw/profiles or explicitly denied/missing
        p_rows = db.execute('select pid, fetched from profile_meta').fetchall()
        p_missing = []
        p_denied_or_gone = 0
        for row in p_rows:
            pid = row['pid']
            if (run.root / 'raw' / 'profiles' / f'{pid}.json').exists():
                continue
            srow = db.execute("select status from items where id=?", (f'profile_batch:single:{pid}',)).fetchone()
            if srow and srow['status'] in ('denied', 'missing'):
                p_denied_or_gone += 1
            else:
                p_missing.append(pid)
        gate('G2 profiles reconciled', len(p_rows) > 0 and not p_missing,
             f'{len(p_rows) - len(p_missing) - p_denied_or_gone} saved, {p_denied_or_gone} denied/missing, '
             f'{len(p_missing)} unaccounted (of {len(p_rows)})')

        # G3: every discovered union either saved in raw/unions or explicitly denied/missing
        u_rows = db.execute('select uid, fetched from union_meta').fetchall()
        u_missing = []
        u_denied_or_gone = 0
        for row in u_rows:
            uid = row['uid']
            if (run.root / 'raw' / 'unions' / f'{uid}.json').exists():
                continue
            srow = db.execute("select status from items where id=?", (f'union_batch:single:{uid}',)).fetchone()
            if srow and srow['status'] in ('denied', 'missing'):
                u_denied_or_gone += 1
            else:
                u_missing.append(uid)
        gate('G3 unions reconciled', not u_missing,
             f'{len(u_rows) - len(u_missing) - u_denied_or_gone} saved, {u_denied_or_gone} denied/missing, '
             f'{len(u_missing)} unaccounted (of {len(u_rows)})')

        # G4: every done media_file exists on disk with matching size + sha256; every *_updated_at profile queried
        bad_media = 0
        done_media = db.execute("select id, path, size, sha256 from items where kind='media_file' and status='done'").fetchall()
        for m in done_media:
            p = run.root / m['path'] if m['path'] else None
            if not p or not p.exists() or p.stat().st_size != m['size'] or not m['sha256']:
                bad_media += 1
        unqueued_ml = 0
        for pfile in (run.root / 'raw' / 'profiles').glob('profile-*.json'):
            pj = json.loads(pfile.read_text(encoding='utf-8'))
            pid = norm_id(pj.get('id'), 'profile')
            for mtype, ts_key in (('photos', 'photos_updated_at'),
                                  ('documents', 'documents_updated_at'),
                                  ('videos', 'videos_updated_at')):
                if pj.get(ts_key) and run.ledger.get(f'mlist:{mtype}:{pid}:1') is None:
                    unqueued_ml += 1
        gate('G4 media complete and hashed', bad_media == 0 and unqueued_ml == 0,
             f'{len(done_media)} files verified, {bad_media} corrupt/missing, {unqueued_ml} unqueried media lists')

        # G5: lossless rebuild from raw/ + zero broken local media references
        try:
            summary = self._build_exports(run, write=False)
            broken = summary['broken_media']
            gate('G5 lossless rebuild & local links', broken == 0 and summary['profiles'] > 0,
                 f'{summary["profiles"]} profiles, {summary["unions"]} unions, {summary["media"]} media, '
                 f'{broken} broken local links')
        except Exception as e:
            gate('G5 lossless rebuild & local links', False, f'rebuild error: {e}')

    # ---------------------------------------------------------------- SITE: export (lossless JSON + GEDCOM 5.5.1)
    def export(self, run):
        self._ensure_schema(run.ledger)
        s = self._build_exports(run, write=True)
        run.log(f'export: {s["profiles"]} profiles, {s["unions"]} unions, {s["media"]} media '
                f'-> out/geni-tree.json, out/geni-tree.ged, _meta/manifest.geni.tsv, _meta/SHA256SUMS')

    def _build_exports(self, run, write=True):
        profiles = {}
        pdir = run.root / 'raw' / 'profiles'
        if pdir.exists():
            for pfile in sorted(pdir.glob('profile-*.json')):
                pj = json.loads(pfile.read_text(encoding='utf-8'))
                pid = norm_id(pj.get('id'), 'profile')
                if pid:
                    profiles[pid] = pj

        unions = {}
        udir = run.root / 'raw' / 'unions'
        if udir.exists():
            for ufile in sorted(udir.glob('union-*.json')):
                uj = json.loads(ufile.read_text(encoding='utf-8'))
                uid = norm_id(uj.get('id'), 'union')
                if uid:
                    unions[uid] = uj

        # Collect media metadata from raw/media_meta/ + local paths from ledger
        media_meta = {}
        mmeta_dir = run.root / 'raw' / 'media_meta'
        if mmeta_dir.exists():
            for mtype in ('photos', 'documents', 'videos'):
                sub = mmeta_dir / mtype
                if not sub.exists():
                    continue
                for mf in sorted(sub.glob('*.json')):
                    mj = json.loads(mf.read_text(encoding='utf-8'))
                    mid = str(mj.get('id') or mf.stem)
                    media_meta[f'{mtype}:{mid}'] = {'mtype': mtype, 'mid': mid, **mj}

        # Map downloaded files from ledger
        file_rows = run.ledger.db.execute(
            "select id, status, path, size, sha256, data from items where kind='media_file'"
        ).fetchall()
        media_out = {}
        broken_media = 0
        for row in file_rows:
            d = run.ledger.data(row)
            mtype, mid = d.get('mtype'), d.get('mid')
            if not mtype or not mid:
                continue
            key = f'{mtype}:{mid}'
            entry = dict(media_meta.get(key, {'mtype': mtype, 'mid': mid}))
            entry['download_status'] = row['status']
            if row['status'] == 'done' and row['path']:
                rel_from_root = row['path']
                abs_p = run.root / rel_from_root
                if not abs_p.exists():
                    broken_media += 1
                # Relative to out/ (for GEDCOM FILE tag and geni-tree.json)
                rel_out = rel_from_root[4:] if rel_from_root.startswith('out/') else rel_from_root
                entry['local_path'] = rel_out
                entry['size'] = row['size']
                entry['sha256'] = row['sha256']
            media_out[key] = entry
        # Include metadata-only items (e.g. --no-videos or external source documents)
        for key, mj in media_meta.items():
            if key not in media_out:
                media_out[key] = dict(mj)

        # Link media to profiles (via tags + mugshots + media_list parent pid)
        profile_media = {pid: [] for pid in profiles}
        for key, m in sorted(media_out.items()):
            mtype, mid = m['mtype'], m['mid']
            if mtype == 'mugshots' and mid in profile_media:
                profile_media[mid].append(key)
                continue
            tagged = set()
            for t in m.get('tags') or []:
                tpid = norm_id(t, 'profile')
                if tpid in profile_media:
                    tagged.add(tpid)
            for tpid in sorted(tagged):
                profile_media[tpid].append(key)
        # Also honor media_list discovery links (in case a media item had no tags array)
        ml_rows = run.ledger.db.execute(
            "select data from items where kind='media_list' and status='done'"
        ).fetchall()
        for row in ml_rows:
            d = run.ledger.data(row)
            mtype, pid, page = d.get('mtype'), d.get('pid'), d.get('page')
            ml_file = run.root / 'raw' / 'media_lists' / str(mtype) / f'{pid}_p{int(page):03d}.json'
            if pid in profile_media and ml_file.exists():
                mj = json.loads(ml_file.read_text(encoding='utf-8'))
                objs = mj.get('results') if isinstance(mj.get('results'), list) else ([mj] if mj.get('id') else [])
                for obj in objs:
                    key = f'{mtype}:{obj.get("id")}'
                    if key in media_out and key not in profile_media[pid]:
                        profile_media[pid].append(key)

        # Attach generation/origin metadata from ledger
        meta_map = {
            r['pid']: {'gen': r['gen'], 'origin': r['origin']}
            for r in run.ledger.db.execute('select pid, gen, origin from profile_meta').fetchall()
        }
        norm_profiles = {}
        for pid, pj in sorted(profiles.items()):
            np = dict(pj)
            np['_archive'] = {
                **(meta_map.get(pid) or {}),
                'media_keys': profile_media.get(pid, []),
            }
            norm_profiles[pid] = np

        tree_json = {
            'schema': 'geni-tree-archive/1',
            'exported_at': core.now(),
            'root_profile': run.ledger.meta('root_profile'),
            'side_gens': run.ledger.meta('side_gens'),
            'stats': {
                'profiles': len(norm_profiles),
                'unions': len(unions),
                'media': len(media_out),
                'media_downloaded': sum(1 for m in media_out.values() if m.get('local_path')),
            },
            'profiles': norm_profiles,
            'unions': unions,
            'media': media_out,
        }

        ged_text = build_gedcom(norm_profiles, unions, media_out, profile_media)

        if write:
            out_dir = run.root / 'out'
            meta_dir = run.root / '_meta'
            out_dir.mkdir(parents=True, exist_ok=True)
            meta_dir.mkdir(parents=True, exist_ok=True)

            json_bytes = (json.dumps(tree_json, ensure_ascii=False, indent=1) + '\n').encode('utf-8')
            ged_bytes = ged_text.encode('utf-8')
            core.write_atomic(out_dir / 'geni-tree.json', json_bytes)
            core.write_atomic(out_dir / 'geni-tree.ged', ged_bytes)

            # Manifest TSV
            lines = ['kind\tid\tstatus\tsize\tsha256\tpath\tnote\n']
            for r in run.ledger.db.execute('select kind, id, status, size, sha256, path, note from items order by kind, id').fetchall():
                vals = [r['kind'], r['id'], r['status'], str(r['size'] or ''), r['sha256'] or '', r['path'] or '',
                        (r['note'] or '').replace('\t', ' ').replace('\n', ' ')]
                lines.append('\t'.join(vals) + '\n')
            core.write_atomic(meta_dir / 'manifest.geni.tsv', ''.join(lines))

            # SHA256SUMS for out/ deliverables
            sums = [
                f'{hashlib.sha256(json_bytes).hexdigest()}  out/geni-tree.json\n',
                f'{hashlib.sha256(ged_bytes).hexdigest()}  out/geni-tree.ged\n',
            ]
            for row in sorted(file_rows, key=lambda r: r['path'] or ''):
                if row['status'] == 'done' and row['path'] and row['sha256']:
                    sums.append(f'{row["sha256"]}  {row["path"]}\n')
            core.write_atomic(meta_dir / 'SHA256SUMS', ''.join(sums))

        return {
            'profiles': len(norm_profiles),
            'unions': len(unions),
            'media': len(media_out),
            'broken_media': broken_media,
        }


# ---------------------------------------------------------------- GEDCOM 5.5.1 writer

def ged_date(d):
    """Convert a Geni Date dict into a GEDCOM 5.5.1 DATE_VALUE (or DATE_PHRASE when non-standard)."""
    if not isinstance(d, dict):
        return ''
    rng = (d.get('range') or '').lower()
    if rng == 'between' and d.get('end_year'):
        start, s_ok = _single_ged_date(d.get('year'), d.get('month'), d.get('day'))
        end, e_ok = _single_ged_date(d.get('end_year'), d.get('end_month'), d.get('end_day'))
        if start and end:
            res = f'BET {start} AND {end}'
            return res if (s_ok and e_ok) else f'({res})'
    core_d, std = _single_ged_date(d.get('year'), d.get('month'), d.get('day'))
    if not core_d:
        return ''
    if d.get('circa'):
        res = f'ABT {core_d}'
    elif rng == 'before':
        res = f'BEF {core_d}'
    elif rng == 'after':
        res = f'AFT {core_d}'
    else:
        res = core_d
    return res if std else f'({res.replace("(", "[").replace(")", "]")})'


def _single_ged_date(year, month, day):
    """Return (date_text, is_standard_gedcom_date)."""
    y_str = str(year).strip() if year is not None else ''
    has_year = bool(y_str and re.fullmatch(r'\d{1,4}', y_str))

    m_int = None
    m_bad = False
    if month is not None and str(month).strip() != '':
        try:
            m_val = int(month)
            if 1 <= m_val <= 12:
                m_int = m_val
            else:
                m_bad = True
        except (TypeError, ValueError):
            m_bad = True

    d_int = None
    if day is not None and str(day).strip() != '':
        try:
            d_val = int(day)
            if 1 <= d_val <= 31:
                d_int = d_val
        except (TypeError, ValueError):
            pass

    if m_bad:
        # Preserve raw Geni values (e.g. swapped DD/MM -> month=31, day=10) as a GEDCOM DATE_PHRASE
        bits = [b for b in (y_str, f'raw month={month}' + (f' day={day}' if day is not None else '')) if b]
        return '; '.join(bits), False

    parts = []
    if d_int is not None and m_int is not None:
        parts.append(str(d_int))
    if m_int is not None:
        parts.append(MONTHS[m_int])
    if y_str:
        parts.append(y_str)
    if not parts:
        return '', False
    return ' '.join(parts), has_year


def ged_place(loc):
    if not isinstance(loc, dict):
        return '', None, None
    if loc.get('formatted_location'):
        place = loc['formatted_location']
    else:
        parts = [loc.get(k) for k in ('place_name', 'city', 'county', 'state', 'state_admin1', 'country') if loc.get(k)]
        # Deduplicate while preserving order
        seen, uniq = set(), []
        for x in parts:
            s = str(x).strip()
            if s and s not in seen:
                seen.add(s)
                uniq.append(s)
        place = ', '.join(uniq)
    return place.replace('\n', ' ').strip(), loc.get('latitude'), loc.get('longitude')


def _ged_name_line(givn, surn, suffix='', fallback=''):
    """Build a GEDCOM 5.5.1 NAME_PERSONAL line with literal '/' sanitized inside name parts."""
    clean = lambda s: str(s or '').replace('/', '|').strip()
    g, s, sfx = clean(givn), clean(surn), clean(suffix)
    if g or s:
        val = f'{g} /{s}/' + (f' {sfx}' if sfx else '')
        return val.strip()
    fb = clean(fallback)
    return f'{fb} //'.strip() if fb else '//'


def ged_lines(level, tag, text):
    """Emit a GEDCOM 5.5.1 text field cleanly wrapped with CONT / CONC (UTF-8 safe).

    - Escapes literal '@' as '@@' per GEDCOM 5.5.1 §2.
    - Keeps every emitted line well under the 255-byte GEDCOM limit even for multi-byte UTF-8.
    - Avoids splitting CONC next to whitespace (or inside '@@') so strict importers don't drop spaces.
    """
    if text is None:
        return []
    s = str(text).replace('\r\n', '\n').replace('\r', '\n').replace('@', '@@')
    out = []
    for li, para in enumerate(s.split('\n')):
        t = tag if li == 0 else 'CONT'
        lv = level if li == 0 else level + 1
        if not para:
            out.append(f'{lv} {t}')
            continue
        pos = 0
        n = len(para)
        first = True
        while pos < n:
            prefix = f'{lv} {t} ' if first else f'{level + 1} CONC '
            max_bytes = 240 - len(prefix.encode('utf-8'))
            # Find largest end index within both char budget (180) and UTF-8 byte budget
            end = min(n, pos + 180)
            while end > pos + 1 and len(para[pos:end].encode('utf-8')) > max_bytes:
                end -= 1
            if end < n:
                # Prefer a cut point where neither side is whitespace and we don't split '@@'
                cut = end
                while cut > pos + 1 and (
                    para[cut - 1] == ' ' or para[cut] == ' '
                    or (para[cut - 1] == '@' and para[cut] == '@')
                ):
                    cut -= 1
                if cut > pos + 1:
                    end = cut
            out.append(prefix + para[pos:end])
            pos = end
            first = False
    return out


def ged_event(out, level, tag, ev, extra_cause=None):
    if not isinstance(ev, dict):
        return
    dt = ged_date(ev.get('date'))
    pl, lat, lon = ged_place(ev.get('location'))
    detail = ev.get('detail') or ev.get('description')
    if not (dt or pl or detail or extra_cause):
        return
    out.append(f'{level} {tag}')
    if dt:
        out.append(f'{level + 1} DATE {dt}')
    if pl:
        out.extend(ged_lines(level + 1, 'PLAC', pl))
        if lat is not None and lon is not None:
            try:
                lf, lof = float(lat), float(lon)
                out.append(f'{level + 2} MAP')
                out.append(f'{level + 3} LATI {"N" if lf >= 0 else "S"}{abs(lf):.6f}')
                out.append(f'{level + 3} LONG {"E" if lof >= 0 else "W"}{abs(lof):.6f}')
            except (TypeError, ValueError):
                pass
    if extra_cause:
        out.extend(ged_lines(level + 1, 'CAUS', extra_cause))
    if detail:
        out.extend(ged_lines(level + 1, 'NOTE', detail))


def build_gedcom(profiles, unions, media_out, profile_media):
    """Build a complete UTF-8 GEDCOM 5.5.1 document from normalized Geni data."""
    indi_id = {pid: f'@I{i + 1}@' for i, pid in enumerate(sorted(profiles))}
    fam_id = {uid: f'@F{i + 1}@' for i, uid in enumerate(sorted(unions))}

    # Media objects (downloaded files) and Source records (documents)
    obje_id = {}
    sour_id = {}
    m_seq = s_seq = 0
    for key, m in sorted(media_out.items()):
        if m.get('local_path'):
            m_seq += 1
            obje_id[key] = f'@M{m_seq}@'
        if m.get('mtype') == 'documents':
            s_seq += 1
            sour_id[key] = f'@S{s_seq}@'

    # Map profile -> FAMC (as child) and FAMS (as partner)
    famc = {pid: [] for pid in profiles}
    fams = {pid: [] for pid in profiles}
    for uid, u in sorted(unions.items()):
        adopted = {norm_id(x, 'profile') for x in (u.get('adopted_children') or [])}
        foster = {norm_id(x, 'profile') for x in (u.get('foster_children') or [])}
        for p in u.get('partners') or []:
            pid = norm_id(p, 'profile')
            if pid in fams and uid not in fams[pid]:
                fams[pid].append(uid)
        for c in u.get('children') or []:
            pid = norm_id(c, 'profile')
            if pid in famc:
                pedi = 'adopted' if pid in adopted else ('foster' if pid in foster else None)
                if not any(x[0] == uid for x in famc[pid]):
                    famc[pid].append((uid, pedi))

    out = [
        '0 HEAD',
        '1 SOUR GENI_ARCHIVE',
        '2 VERS 1.0',
        '2 NAME Geni Local Archive',
        '1 DEST ANY',
        f'1 DATE {time.strftime("%d %b %Y").upper()}',
        '1 GEDC',
        '2 VERS 5.5.1',
        '2 FORM LINEAGE-LINKED',
        '1 CHAR UTF-8',
    ]

    # INDI records
    for pid, p in sorted(profiles.items()):
        out.append(f'0 {indi_id[pid]} INDI')
        givn = ' '.join(x for x in (p.get('first_name'), p.get('middle_name')) if x).strip()
        # Use maiden_name as birth surname when present; keep married last_name as secondary NAME
        birth_surn = (p.get('maiden_name') or p.get('last_name') or '').strip()
        suffix = (p.get('suffix') or '').strip()
        full = _ged_name_line(givn, birth_surn, suffix=suffix,
                              fallback=p.get('name') or p.get('display_name') or pid)
        out.extend(ged_lines(1, 'NAME', full))
        if givn:
            out.extend(ged_lines(2, 'GIVN', givn))
        if birth_surn:
            out.extend(ged_lines(2, 'SURN', birth_surn))
        if suffix:
            out.extend(ged_lines(2, 'NSFX', suffix))
        if p.get('nicknames'):
            nicks = ', '.join(str(x) for x in p['nicknames'] if x) if isinstance(p['nicknames'], list) else str(p['nicknames'])
            if nicks:
                out.extend(ged_lines(2, 'NICK', nicks))
        if p.get('maiden_name') and p.get('last_name') and p['maiden_name'] != p['last_name']:
            out.extend(ged_lines(1, 'NAME', _ged_name_line(givn, p['last_name'])))
            out.append('2 TYPE married')
        # Multilingual names
        if isinstance(p.get('names'), dict):
            for loc, nm in sorted(p['names'].items()):
                if not isinstance(nm, dict):
                    continue
                lg = ' '.join(x for x in (nm.get('first_name'), nm.get('middle_name')) if x).strip()
                ls = (nm.get('maiden_name') or nm.get('last_name') or '').strip()
                if lg or ls:
                    out.extend(ged_lines(1, 'NAME', _ged_name_line(lg, ls)))
                    out.append('2 TYPE aka')
                    out.extend(ged_lines(2, 'NOTE', f'locale: {loc}'))

        g = (p.get('gender') or '').lower()
        out.append(f'1 SEX {"M" if g == "male" else ("F" if g == "female" else "U")}')

        ged_event(out, 1, 'BIRT', p.get('birth'))
        ged_event(out, 1, 'BAPM', p.get('baptism'))
        ged_event(out, 1, 'DEAT', p.get('death'), extra_cause=p.get('cause_of_death'))
        if not p.get('death') and p.get('is_alive') is False:
            out.append('1 DEAT Y')
            if p.get('cause_of_death'):
                out.extend(ged_lines(2, 'CAUS', p['cause_of_death']))
        ged_event(out, 1, 'BURI', p.get('burial'))

        if p.get('occupation'):
            out.extend(ged_lines(1, 'OCCU', p['occupation']))
        if isinstance(p.get('current_residence'), dict):
            pl, _, _ = ged_place(p['current_residence'])
            if pl:
                out.append('1 RESI')
                out.extend(ged_lines(2, 'PLAC', pl))

        for ev in p.get('events') or []:
            if not isinstance(ev, dict):
                continue
            ev_name = (ev.get('name') or ev.get('event_type') or 'Event').strip()
            if ev_name.lower() in ('birth', 'baptism', 'death', 'burial'):
                continue
            out.append('1 EVEN')
            out.extend(ged_lines(2, 'TYPE', ev_name))
            dt = ged_date(ev.get('date'))
            if dt:
                out.append(f'2 DATE {dt}')
            pl, _, _ = ged_place(ev.get('location'))
            if pl:
                out.extend(ged_lines(2, 'PLAC', pl))
            if ev.get('description'):
                out.extend(ged_lines(2, 'NOTE', ev['description']))

        for uid, pedi in famc.get(pid, ()):
            out.append(f'1 FAMC {fam_id[uid]}')
            if pedi:
                out.append(f'2 PEDI {pedi}')
        for uid in fams.get(pid, ()):
            out.append(f'1 FAMS {fam_id[uid]}')

        # Notes: about_me + multilingual detail_strings + Geni provenance
        notes = []
        if p.get('about_me'):
            notes.append(str(p['about_me']).strip())
        if isinstance(p.get('detail_strings'), dict):
            for loc, fields in sorted(p['detail_strings'].items()):
                if not isinstance(fields, dict):
                    continue
                for fk, fv in sorted(fields.items()):
                    if fv and str(fv).strip() != (p.get('about_me') or '').strip():
                        notes.append(f'[{loc} {fk}]\n{str(fv).strip()}')
        if notes:
            out.extend(ged_lines(1, 'NOTE', '\n\n'.join(notes)))
        if p.get('profile_url'):
            out.extend(ged_lines(1, 'NOTE', f'Geni profile: {p["profile_url"]}'))

        for mkey in profile_media.get(pid, ()):
            if mkey in obje_id:
                out.append(f'1 OBJE {obje_id[mkey]}')
            if mkey in sour_id:
                out.append(f'1 SOUR {sour_id[mkey]}')

        out.append(f'1 REFN {pid}')
        if p.get('guid'):
            out.append(f'1 _UID {p["guid"]}')

    # FAM records
    for uid, u in sorted(unions.items()):
        out.append(f'0 {fam_id[uid]} FAM')
        partners = [norm_id(x, 'profile') for x in (u.get('partners') or [])]
        partners = [x for x in partners if x in indi_id]
        husb, wife, extra_p = None, None, []
        for pid in partners:
            g = (profiles[pid].get('gender') or '').lower()
            if g == 'male' and husb is None:
                husb = pid
            elif g == 'female' and wife is None:
                wife = pid
            else:
                extra_p.append(pid)
        for pid in extra_p:
            if husb is None:
                husb = pid
            elif wife is None:
                wife = pid
        if husb:
            out.append(f'1 HUSB {indi_id[husb]}')
        if wife:
            out.append(f'1 WIFE {indi_id[wife]}')
        for c in u.get('children') or []:
            cid = norm_id(c, 'profile')
            if cid in indi_id:
                out.append(f'1 CHIL {indi_id[cid]}')
        marr = u.get('marriage')
        if not marr and (u.get('marriage_date') or u.get('marriage_location')):
            marr = {'date': u.get('marriage_date'), 'location': u.get('marriage_location')}
        ged_event(out, 1, 'MARR', marr)
        ged_event(out, 1, 'DIV', u.get('divorce'))
        if u.get('status') == 'ex_spouse' and not u.get('divorce'):
            out.append('1 DIV Y')
        out.append(f'1 REFN {uid}')

    # OBJE records
    for key, oid in obje_id.items():
        m = media_out[key]
        out.append(f'0 {oid} OBJE')
        path = m['local_path']
        out.extend(ged_lines(1, 'FILE', path))
        ext = Path(path).suffix.lstrip('.').lower() or 'jpg'
        out.append(f'2 FORM {ext}')
        if m.get('title'):
            out.extend(ged_lines(2, 'TITL', m['title']))
        mnotes = []
        if m.get('description'):
            mnotes.append(str(m['description']).strip())
        if m.get('attribution'):
            mnotes.append(f'Attribution: {m["attribution"]}')
        if isinstance(m.get('date'), dict):
            dt = ged_date(m['date'])
            if dt:
                mnotes.append(f'Date: {dt}')
        elif m.get('date'):
            mnotes.append(f'Date: {m["date"]}')
        if mnotes:
            out.extend(ged_lines(1, 'NOTE', '\n'.join(mnotes)))

    # SOUR records (documents)
    for key, sid in sour_id.items():
        m = media_out[key]
        out.append(f'0 {sid} SOUR')
        out.extend(ged_lines(1, 'TITL', m.get('title') or m['mid']))
        if m.get('attribution'):
            out.extend(ged_lines(1, 'AUTH', m['attribution']))
        txt = []
        if m.get('description'):
            txt.append(str(m['description']).strip())
        if m.get('source_url'):
            txt.append(f'Source URL: {m["source_url"]}')
        if txt:
            out.extend(ged_lines(1, 'TEXT', '\n'.join(txt)))
        if key in obje_id:
            out.append(f'1 OBJE {obje_id[key]}')

    out.append('0 TRLR')
    return '\n'.join(out) + '\n'


if __name__ == '__main__':
    sys.exit(core.main(Site()))
