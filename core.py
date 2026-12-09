"""Generic HTTP archiver engine (stdlib-only: pacing, self-healing, SQLite ledger, resumable downloads).

Everything a site package needs except knowledge of the site: the privacy guard, a paced
single-connection HTTP client with exact header order, cookie jar, self-healing on overload,
stop/exit handling, the SQLite ledger, resumable downloads, disk reserve, raw-page store,
logging and the status report. The site adapter (<name>.py) subclasses Site.

Python >= 3.10, standard library only.
"""

CORE_VERSION = '1.0.1'

import argparse
import email.utils
import getpass
import gzip
import hashlib
import http.client
import http.cookiejar
import json
import os
import random
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------- exit codes (skill standard)

EXIT = {
    'done': 0,        # finished, or --limit reached
    'config': 1,      # configuration problem; read the message
    'stopped': 2,     # STOP file, stop.sh, Ctrl-C, SIGTERM; run.sh resumes
    'session': 3,     # login/session lost; fresh cookies, then run.sh
    'blocked': 4,     # refusals in a row (403/451) or a ban message; VPN or wait
    'waf': 5,         # WAF fingerprint block (409); stop, rethink headers
    'failures': 6,    # repeated failures after self-healing gave up
    'preflight': 7,   # preflight failed
    'disk': 8,        # disk reserve would be crossed
    'privacy': 9,     # privacy guard refused a request
    'anomaly': 10,    # unrecognised response; page saved under _state/anomalies
}
EXIT_LEGEND = ('exit codes: 0 done  1 config  2 stopped  3 session lost  4 blocked (VPN?)  5 WAF  '
               '6 repeated failures  7 preflight failed  8 disk reserve  9 privacy guard  10 anomaly')


class Stop(Exception):
    """Clean stop requested."""


class Die(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code, self.msg = code, msg


class PrivacyAbort(Exception):
    pass


class Anomaly(Exception):
    """Raise from the adapter when a response doesn't look like anything the parser knows."""
    def __init__(self, msg, body=None, url=''):
        super().__init__(msg)
        self.body, self.url = body, url


def now():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def human(n):
    n = n or 0
    for unit, f in (('TB', 1e12), ('GB', 1e9), ('MB', 1e6), ('KB', 1e3)):
        if n >= f:
            return f'{n / f:.2f} {unit}'
    return f'{n} B'


# ---------------------------------------------------------------- browser identity
# One stock browser, the same everywhere. Update CHROME_MAJOR (and HEADERS_DATE) to the current
# stable Chrome when updated; preflight warns when the set is older than 180 days.
# Never add names, emails, handles, "contact", tool names or anything identifying.

CHROME_MAJOR = '155'          # stable on 2026-10-06 (two-week releases since Chrome 153)
HEADERS_DATE = '2026-10-14'


def sec_ch_ua(major):
    """The brand list Chrome sends for a major version (Chromium's GREASE rule: the fake brand's
    punctuation, its version and the order all follow from the major number). Example for Chrome 140:
    "Chromium";v="140", "Not=A?Brand";v="24", "Google Chrome";v="140"."""
    m = int(major)
    chars = ' (:-./);=?_'
    grease = (f'Not{chars[m % len(chars)]}A{chars[(m + 1) % len(chars)]}Brand', ('8', '99', '24')[m % 3])
    brands = [grease, ('Chromium', str(m)), ('Google Chrome', str(m))]
    orders = ((0, 1, 2), (0, 2, 1), (1, 0, 2), (1, 2, 0), (2, 0, 1), (2, 1, 0))
    out = [None] * 3
    for i, pos in enumerate(orders[m % 6]):
        out[pos] = brands[i]
    return ', '.join(f'"{b}";v="{v}"' for b, v in out)


UA = (f'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      f'(KHTML, like Gecko) Chrome/{CHROME_MAJOR}.0.0.0 Safari/537.36')
_CH = (('sec-ch-ua', sec_ch_ua(CHROME_MAJOR)),
       ('sec-ch-ua-mobile', '?0'),
       ('sec-ch-ua-platform', '"Windows"'))

# Header profiles: (name, value) in the order Chrome sends them. Host is filled in per request.
PROFILES = {
    # typed-URL navigation to an HTML page
    'page': (('Host', None), ('Connection', 'keep-alive')) + _CH + (
        ('Upgrade-Insecure-Requests', '1'),
        ('User-Agent', UA),
        ('Accept', 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,'
                   'image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7'),
        ('Sec-Fetch-Site', 'none'),
        ('Sec-Fetch-Mode', 'navigate'),
        ('Sec-Fetch-User', '?1'),
        ('Sec-Fetch-Dest', 'document'),
        ('Accept-Encoding', 'gzip, deflate'),
        ('Accept-Language', 'en-US,en;q=0.9'),
    ),
    # file download (media, archives): no compression so byte counts and Range stay exact
    'file': (('Host', None), ('Connection', 'keep-alive')) + _CH + (
        ('Upgrade-Insecure-Requests', '1'),
        ('User-Agent', UA),
        ('Accept', '*/*'),
        ('Sec-Fetch-Site', 'same-origin'),
        ('Sec-Fetch-Mode', 'no-cors'),
        ('Sec-Fetch-Dest', 'empty'),
        ('Accept-Encoding', 'identity'),
        ('Accept-Language', 'en-US,en;q=0.9'),
    ),
    # XHR/fetch to a JSON endpoint
    'json': (('Host', None), ('Connection', 'keep-alive')) + _CH + (
        ('User-Agent', UA),
        ('Accept', 'application/json, text/plain, */*'),
        ('Sec-Fetch-Site', 'same-origin'),
        ('Sec-Fetch-Mode', 'cors'),
        ('Sec-Fetch-Dest', 'empty'),
        ('Accept-Encoding', 'gzip, deflate'),
        ('Accept-Language', 'en-US,en;q=0.9'),
    ),
}
# Headers a request may add after the profile (values are still identity-checked).
EXTRA_OK = ('Referer', 'Origin', 'Range', 'If-Range', 'Cookie', 'Authorization', 'Content-Type', 'Content-Length')

# ---------------------------------------------------------------- privacy guard

FORBIDDEN = ('@', 'contact', 'mailto', 'python', 'urllib', 'python-requests', 'curl', 'wget',
             'crawl', 'scrap', 'research', 'archiv', 'bot/', 'spider', 'httpclient')
_GENERIC = {'local', 'localhost', 'localdomain', 'root', 'user', 'admin', 'home', 'fedora',
            'linux', 'none', 'true', 'false', 'test', 'build', 'main'}
IDENTITY_FILES = ()


def identity_tokens():
    """Strings that identify this machine or its user. Derived at run time, never stored or logged."""
    toks = set()

    def add(v):
        v = (v or '').strip().lower()
        for part in re.split(r'[@\s._+\-/]+', v) + [v]:
            if len(part) >= 4 and part not in _GENERIC:
                toks.add(part)

    for k in ('USER', 'LOGNAME', 'HOSTNAME', 'NAME', 'EMAIL', 'GIT_AUTHOR_NAME',
              'GIT_AUTHOR_EMAIL', 'GIT_COMMITTER_NAME', 'GIT_COMMITTER_EMAIL'):
        add(os.environ.get(k))
    try:
        add(getpass.getuser())
    except Exception:
        pass
    add(socket.gethostname())
    add(Path.home().name)
    for key in ('user.email', 'user.name'):
        try:
            add(subprocess.run(['git', 'config', '--global', key], capture_output=True,
                               text=True, timeout=5).stdout)
        except Exception:
            pass
    for f in IDENTITY_FILES:
        try:
            for line in f.read_text(encoding='utf-8').splitlines():
                if line.strip() and not line.startswith('#'):
                    add(line)
        except OSError:
            pass
    return toks


class Guard:
    """Refuses any request that isn't the exact shape intended. Called before every request and redirect hop."""

    def __init__(self, hosts, methods=('GET', 'HEAD')):
        self.hosts = {h.lower() for h in hosts}
        self.methods = set(methods)
        self._tokens = None

    @property
    def tokens(self):
        if self._tokens is None:
            self._tokens = identity_tokens()
        return self._tokens

    def check(self, method, host, target, headers, profile, body=b''):
        if method not in self.methods:
            raise PrivacyAbort(f'method {method} not allowed')
        if host.lower() not in self.hosts:
            raise PrivacyAbort(f'host {host} not in the allow-list')
        prof = PROFILES[profile]
        n = len(prof)
        names = [k for k, _ in headers]
        if names[:n] != [k for k, _ in prof]:
            raise PrivacyAbort('header order differs from the profile')
        for (k, v), (pk, pv) in zip(headers[:n], prof):
            if pv is not None and v != pv:
                raise PrivacyAbort(f'header {k} differs from the profile')
        for k in names[n:]:
            if k not in EXTRA_OK:
                raise PrivacyAbort(f'header {k} not allowed')
        fixed = ' '.join(f'{k}: {v}' for k, v in headers[:n] if k != 'Host').lower()
        for bad in FORBIDDEN:
            if bad in fixed:
                raise PrivacyAbort(f'forbidden string {bad!r} in the header set')
        everything = ' '.join([host, urllib.parse.unquote(target), fixed]
                              + [f'{k}: {v}' for k, v in headers[n:]]).lower()
        if body:
            everything += ' ' + urllib.parse.unquote_plus(body.decode('utf-8', 'replace')).lower()
        for tok in self.tokens:
            if tok in everything:
                raise PrivacyAbort('a local identity string was found in the request')


# ---------------------------------------------------------------- HTTP client

class Response:
    def __init__(self, status, headers, body, url, chain, raw=None):
        self.status = status
        self.headers = headers          # list of (name, value) as received
        self.body = body                # decoded bytes (b'' for streamed or HEAD)
        self.url = url                  # final URL after redirects
        self.chain = chain              # [(status, url), ...] redirect hops before the final one
        self.raw = raw                  # the live http.client response while streaming

    def header(self, name, default=None):
        name = name.lower()
        for k, v in self.headers:
            if k.lower() == name:
                return v
        return default

    def text(self, encoding=None):
        if encoding is None:
            m = re.search(r'charset=([\w-]+)', self.header('Content-Type', '') or '', re.I)
            encoding = m.group(1) if m else 'utf-8'
        return self.body.decode(encoding, 'replace')


class _MsgShim:
    """Lets http.cookiejar read Set-Cookie from an http.client response."""
    def __init__(self, msg):
        self._msg = msg

    def info(self):
        return self._msg


class Client:
    """One request at a time, paced from the end of the previous response, exact header order.

    SCRAPER_TEST_ADDR=127.0.0.1:PORT sends every connection there over plain HTTP while keeping
    the real Host header, so tests exercise the real guard and the real request bytes."""

    def __init__(self, guard, delay=(2.9, 3.1), timeout=60, cookies=None, live_cookies=None,
                 stop_check=None, max_redirects=5, deadline=180):
        self.guard = guard
        self.deadline = deadline        # hard limit for one non-streamed request (a dripping server)
        self.delay = delay
        self.timeout = timeout
        self.conns = {}
        self.last = 0.0
        self.n = 0
        self.stop_check = stop_check or (lambda: None)
        self.max_redirects = max_redirects
        self.test_addr = os.environ.get('SCRAPER_TEST_ADDR')
        self.jar = None
        self.live_cookies = live_cookies
        if cookies:
            self.load_cookies(cookies, live_cookies)

    # -- cookies (Netscape format, as exported from a browser)
    def load_cookies(self, path, live=None):
        """A newer browser export wins over the rotating live jar."""
        src = Path(path)
        if live and Path(live).exists() and (not src.exists() or Path(live).stat().st_mtime > src.stat().st_mtime):
            src = Path(live)
        if not src.exists():
            raise Die('config', f'no cookie file {path}')
        self.jar = http.cookiejar.MozillaCookieJar()
        self.jar.load(str(src), ignore_discard=True, ignore_expires=True)

    def save_cookies(self):
        if self.jar is not None and self.live_cookies:
            tmp = str(self.live_cookies) + '.tmp'
            self.jar.save(tmp, ignore_discard=True, ignore_expires=True)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.live_cookies)

    # -- connections
    def _conn(self, scheme, host, port):
        key = (scheme, host, port)
        c = self.conns.get(key)
        if c is None:
            if self.test_addr:
                th, tp = self.test_addr.rsplit(':', 1)
                c = http.client.HTTPConnection(th, int(tp), timeout=self.timeout)
            elif scheme == 'https':
                c = http.client.HTTPSConnection(host, port or 443, timeout=self.timeout)
            else:
                c = http.client.HTTPConnection(host, port or 80, timeout=self.timeout)
            self.conns[key] = c
        return c

    def close(self):
        for c in self.conns.values():
            try:
                c.close()
            except Exception:
                pass
        self.conns = {}

    def pace(self):
        until = self.last + random.uniform(*self.delay)
        while True:
            self.stop_check()
            wait = until - time.monotonic()
            if wait <= 0:
                return
            time.sleep(min(wait, 1.0))

    def build_headers(self, host, profile, extra=(), url=''):
        headers = [(k, host if k == 'Host' else v) for k, v in PROFILES[profile]]
        extra = list(extra)
        if self.jar is not None and url:
            req = urllib.request.Request(url)
            self.jar.add_cookie_header(req)
            ck = req.get_header('Cookie')
            if ck:
                extra.append(('Cookie', ck))
        return headers + extra

    def request(self, method, url, profile='page', extra=(), body=None, stream=False, follow=True):
        """Send one paced request (following redirects, each hop guarded and paced).
        Network errors raise OSError/HTTPException; the caller classifies status codes.
        Non-streamed requests also get a hard wall-clock deadline (TimeoutError)."""
        if stream or not self.deadline or threading.current_thread() is not threading.main_thread():
            return self._request(method, url, profile, extra, body, stream, follow)

        def _alarm(*_):
            raise TimeoutError(f'no complete answer within {self.deadline} s')
        old = signal.signal(signal.SIGALRM, _alarm)
        signal.setitimer(signal.ITIMER_REAL, self.deadline)
        try:
            return self._request(method, url, profile, extra, body, stream, follow)
        except TimeoutError:
            self.close()
            self.last = time.monotonic()
            raise
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old)

    def _request(self, method, url, profile, extra, body, stream, follow):
        chain = []
        for _hop in range(self.max_redirects + 1):
            u = urllib.parse.urlsplit(url)
            host = u.hostname or ''
            target = (u.path or '/') + (f'?{u.query}' if u.query else '')
            headers = self.build_headers(u.netloc, profile, extra, url)
            self.guard.check(method, host, target, headers, profile, body or b'')
            self.pace()
            for attempt in (1, 2):
                key = (u.scheme, host, u.port)
                reused = key in self.conns
                try:
                    c = self._conn(u.scheme, host, u.port)
                    c.putrequest(method, target, skip_host=True, skip_accept_encoding=True)
                    for k, v in headers:
                        c.putheader(k, v)
                    c.endheaders(body)
                    r = c.getresponse()
                    break
                except (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError):
                    # a kept-alive connection the server had already closed: retry once on a fresh one,
                    # as browsers do. A fresh connection failing is a real failure.
                    self.close()
                    if attempt == 2 or not reused:
                        self.last = time.monotonic()
                        raise
                except BaseException:
                    self.close()
                    self.last = time.monotonic()
                    raise
            self.n += 1
            if self.jar is not None:
                self.jar.extract_cookies(_MsgShim(r.msg), urllib.request.Request(url))
                self.save_cookies()
            hdrs = list(r.getheaders())
            loc = r.getheader('Location')
            if follow and r.status in (301, 302, 303, 307, 308) and loc:
                r.read()
                self._after(r)
                chain.append((r.status, url))
                url = urllib.parse.urljoin(url, loc)
                if r.status == 303:
                    method, body = 'GET', None
                continue
            if stream:
                return Response(r.status, hdrs, b'', url, chain, raw=r)
            try:
                data = r.read()             # also for HEAD: finishes the response so the connection can be reused
            except BaseException:
                self.close()
                self.last = time.monotonic()
                raise
            self._after(r)
            return Response(r.status, hdrs, decode_body(data, r.getheader('Content-Encoding')), url, chain)
        raise Anomaly(f'more than {self.max_redirects} redirects', url=url)

    def finish_stream(self, resp):
        """After a streamed response: drop the connection if the body wasn't read to the end."""
        if not resp.raw.isclosed():
            self.close()
            self.last = time.monotonic()
        else:
            self._after(resp.raw)

    def _after(self, r):
        self.last = time.monotonic()
        if (r.getheader('Connection') or '').lower() == 'close' or r.will_close:
            self.close()


def decode_body(data, enc):
    enc = (enc or '').lower().strip()
    if enc in ('', 'identity'):
        return data
    if enc == 'gzip':
        return gzip.decompress(data)
    if enc == 'deflate':
        try:
            return zlib.decompress(data)
        except zlib.error:
            return zlib.decompress(data, -15)
    raise Anomaly(f'unexpected Content-Encoding {enc}')


# ---------------------------------------------------------------- ledger

SCHEMA = """
create table if not exists items (
  id text primary key,          -- adapter-chosen stable key (URL, numeric id, slug/file, ...)
  kind text not null,           -- adapter-defined: 'page', 'file', 'listing', ...
  url text,
  seq integer,                  -- processing order within a kind
  status text not null default 'todo',
  tries integer not null default 0,
  http integer,
  size integer,
  sha256 text,
  path text,                    -- output file, relative to the package root
  parent text,                  -- id of the item that discovered this one
  data text,                    -- JSON: whatever the adapter extracted
  note text,
  first_seen text, updated text, done_at text);
create index if not exists items_kind_status on items (kind, status, seq);
create table if not exists events (ts text, kind text, detail text);
create table if not exists meta (k text primary key, v text);
"""
# Statuses: 'todo' -> 'done' for the happy path; adapters may use intermediate ones.
# Terminal, non-fatal: missing (404/gone), unavailable, denied, collision, duplicate, skipped,
# error (tries exhausted). None of them stops the run.
TERMINAL = ('done', 'missing', 'unavailable', 'denied', 'collision', 'duplicate', 'skipped', 'error')


class Ledger:
    def __init__(self, path):
        self.db = sqlite3.connect(str(path), timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute('pragma journal_mode=wal')
        self.db.executescript(SCHEMA)

    def add(self, id, kind, url=None, seq=None, parent=None, data=None):
        """Insert if new; returns True when the item was not known before."""
        cur = self.db.execute(
            'insert or ignore into items (id, kind, url, seq, parent, data, first_seen, updated) '
            'values (?,?,?,?,?,?,?,?)',
            (str(id), kind, url, seq, parent, json.dumps(data, ensure_ascii=False) if data is not None else None,
             now(), now()))
        self.db.commit()
        return cur.rowcount == 1

    def get(self, id):
        return self.db.execute('select * from items where id=?', (str(id),)).fetchone()

    def set(self, id, **fields):
        if 'data' in fields and not isinstance(fields['data'], (str, type(None))):
            fields['data'] = json.dumps(fields['data'], ensure_ascii=False)
        fields['updated'] = now()
        if fields.get('status') == 'done':
            fields.setdefault('done_at', now())
        cols = ', '.join(f'{k}=?' for k in fields)
        self.db.execute(f'update items set {cols} where id=?', (*fields.values(), str(id)))
        self.db.commit()

    def data(self, row):
        return json.loads(row['data']) if row['data'] else {}

    def pending(self, kind=None, statuses=('todo',), limit=None):
        q = f'select * from items where status in ({",".join("?" * len(statuses))})'
        args = list(statuses)
        if kind:
            q += ' and kind=?'
            args.append(kind)
        q += ' order by kind, coalesce(seq, 0), rowid'
        if limit:
            q += f' limit {int(limit)}'
        return self.db.execute(q, args).fetchall()

    def counts(self):
        return self.db.execute('select kind, status, count(*) n, sum(size) bytes from items '
                               'group by kind, status order by kind, status').fetchall()

    def event(self, kind, detail=''):
        self.db.execute('insert into events values (?,?,?)', (now(), kind, detail))
        self.db.commit()

    def meta(self, k, v=None):
        if v is None:
            r = self.db.execute('select v from meta where k=?', (k,)).fetchone()
            return r['v'] if r else None
        self.db.execute('insert or replace into meta values (?,?)', (k, str(v)))
        self.db.commit()


# ---------------------------------------------------------------- the run

class Run:
    """Owns the client, ledger, logs, streak counters, self-healing and the stop logic."""

    def __init__(self, site, args, root):
        self.site, self.a, self.root = site, args, Path(root)
        self.state = self.root / '_state'
        self.logs = self.state / 'logs'
        self.logs.mkdir(parents=True, exist_ok=True)
        self.logf = open(self.logs / 'fetch.log', 'a', buffering=1, encoding='utf-8')
        self.ledger = Ledger(self.state / f'{site.NAME}.sqlite')
        self.ledger.meta('core_version', CORE_VERSION)
        self.stopping = False
        cookies = live = None
        if site.COOKIES:
            cookies, live = self.root / site.COOKIES, self.state / 'cookies-live.txt'
        self.client = Client(Guard(site.HOSTS, site.METHODS), delay=(args.delay_min, args.delay_max),
                             timeout=args.timeout, cookies=cookies, live_cookies=live,
                             stop_check=self.check_stop, deadline=args.deadline)
        self.fail_streak = self.busy_streak = self.block_streak = 0
        self.unhealthy_since = None

    # -- logging
    def log(self, msg):
        line = f'{now()} {msg}'
        print(line, flush=True)
        self.logf.write(line + '\n')

    def die(self, code, msg):
        raise Die(code, msg)

    def check_stop(self):
        if self.stopping or (self.root / 'STOP').exists():
            raise Stop()

    def sleep(self, seconds):
        if seconds <= 0:
            return self.check_stop()
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.check_stop()
            time.sleep(min(1.0, max(0.0, end - time.monotonic())))

    # -- requests with classification and self-healing
    def fetch(self, url, what='', profile='page', extra=(), method='GET', body=None, ok=(200,),
              stream=False, follow=True):
        """One request through the guard, with streak accounting. Returns the Response, or None on a
        network failure (already counted). Overload replies are retried here after a back-off; refusals,
        WAF and runaway failures end the run with the matching exit code."""
        what = what or url
        while True:
            try:
                r = self.client.request(method, url, profile, extra, body, stream=stream, follow=follow)
            except (Stop, Die, PrivacyAbort, Anomaly, KeyboardInterrupt):
                raise
            except (http.client.HTTPException, OSError) as e:
                self.outcome('fail', f'{what}: {type(e).__name__}: {str(e)[:120]}')
                return None
            kind = self.site.classify(r)
            if kind == 'busy':
                if stream:
                    r.raw.close()
                    self.client.close()
                self.outcome('busy', f'{r.status} {what}')
                continue
            self.outcome(kind or 'ok', f'{r.status} {what}')
            return r

    def outcome(self, kind, what):
        if kind == 'ok':
            if self.unhealthy_since:
                self.log('server healthy again; resuming')
            self.fail_streak = self.busy_streak = self.block_streak = 0
            self.unhealthy_since = None
            return
        if kind == 'waf':
            self.die('waf', f'WAF fingerprint block: {what}. Do not retry; the header set may need adjusting')
        if kind == 'banned':
            self.die('blocked', f'ban message: {what}. Do not retry')
        if kind == 'session':
            self.die('session', f'session lost: {what}. Put a fresh cookie export in place, then ./run.sh')
        if kind == 'blocked':
            self.block_streak += 1
            if self.block_streak >= self.a.max_blocked:
                self.die('blocked', f'{self.block_streak} refusals in a row (403/451), last: {what}. '
                                    'If the site now needs a VPN, connect it and ./run.sh again (resumes)')
            return
        if kind == 'busy':
            self.busy_streak += 1
            steps = [int(x) for x in str(self.a.backoff).split(',') if x.strip()]
            if self.busy_streak <= len(steps):
                pause = steps[self.busy_streak - 1]
                self.log(f'server busy ({what}); backing off {pause} s')
                self.sleep(pause)
            else:
                self.heal(what)
            return
        if kind == 'fail':
            self.fail_streak += 1
            self.log(f'network failure {self.fail_streak}: {what}')
            if self.fail_streak >= self.a.heal_after:
                self.heal(what)
            else:
                self.sleep(min(60, 5 * self.fail_streak))

    def heal(self, what):
        """Pause and probe until the server answers well again; give up after --max-pause (exit 6)."""
        if self.unhealthy_since is None:
            self.unhealthy_since = time.monotonic()
        while True:
            waited = time.monotonic() - self.unhealthy_since
            if waited >= self.a.max_pause:
                self.die('failures', f'server unhealthy for {waited / 3600:.1f} h (limit --max-pause), last: {what}')
            self.log(f'server in trouble ({what}); pausing {self.a.pause // 60} min, then probing')
            self.sleep(self.a.pause)
            if self.probe_health():
                self.log('probe ok; resuming')
                self.fail_streak = 0
                self.busy_streak = 0
                return
            self.log('probe failed; still unhealthy')

    def probe_health(self):
        url = self.site.health_url()
        t0 = time.monotonic()
        try:
            r = self.client.request('HEAD' if 'HEAD' in self.site.METHODS else 'GET', url, 'page')
        except (http.client.HTTPException, OSError):
            return False
        return r.status < 400 and time.monotonic() - t0 < self.a.health_seconds + self.a.delay_max

    # -- per-item failure accounting
    def bump(self, id, note, http=None):
        row = self.ledger.get(id)
        tries = (row['tries'] or 0) + 1
        status = 'error' if tries >= self.a.max_tries else row['status']
        self.ledger.set(id, tries=tries, status=status, note=note[:500], http=http)
        self.log(f'{"GAVE UP" if status == "error" else "retry later"} [{tries}/{self.a.max_tries}] {id}: {note[:160]}')

    # -- files
    def check_disk(self, need, where=None):
        free = shutil.disk_usage(where or self.root).free
        if free - need < self.a.reserve_gb * 1e9:
            self.die('disk', f'free {human(free)} minus {human(need)} would leave less than the '
                             f'{self.a.reserve_gb:g} GB reserve; free space or pass --reserve-gb, then ./run.sh')

    def download(self, url, dest, expect=None, what='', extra=()):
        """Resumable streamed GET into dest.part; dest appears only when complete.
        Returns (True, info) or (False, note). 404 -> (False, '404')."""
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + '.part')
        have = part.stat().st_size if part.exists() else 0
        if expect:
            self.check_disk(max(expect - have, 0), dest.parent)
        hdr = list(extra) + ([('Range', f'bytes={have}-')] if have else [])
        r = self.fetch(url, what or dest.name, profile='file', extra=hdr, stream=True)
        if r is None:
            return False, 'network failure'
        try:
            if r.status == 416 and have:
                total = _range_total(r)
                if total == have:
                    os.replace(part, dest)
                    return True, {'size': have, 'last_modified': r.header('Last-Modified'), 'resumed': True}
                part.unlink()
                return False, f'416 with {have} bytes on disk (server total {total}); restarting next time'
            if r.status == 404:
                return False, '404'
            if r.status == 200:
                have, mode = 0, 'wb'
            elif r.status == 206 and have:
                cr = r.header('Content-Range', '')
                if not cr.startswith(f'bytes {have}-'):
                    return False, f'bad Content-Range {cr!r} for resume at {have}'
                mode = 'ab'
            else:
                return False, f'HTTP {r.status}'
            if (r.header('Content-Encoding') or 'identity').lower() != 'identity':
                return False, f'compressed download ({r.header("Content-Encoding")}); refusing to store'
            cl = r.header('Content-Length', '')
            total = _range_total(r) if r.status == 206 else (int(cl) if cl.isdigit() else None)
            if total and total != expect:
                self.check_disk(total - have, dest.parent)
            t0, got = time.monotonic(), 0
            with open(part, mode) as f:
                while True:
                    chunk = r.raw.read(1 << 16)
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
                    if self.stopping or (self.root / 'STOP').exists():
                        f.flush()
                        self.client.close()
                        raise Stop()
            size = part.stat().st_size
            if total is not None and size != total:
                self.client.close()
                self.outcome('fail', f'short read {what}')
                return False, f'short read: {size} of {total} bytes kept for resume'
            os.replace(part, dest)
            dt = max(time.monotonic() - t0, 1e-6)
            return True, {'size': size, 'last_modified': r.header('Last-Modified'), 'resumed': bool(have),
                          'mbps': round(got / dt / 1e6, 3)}
        except (http.client.HTTPException, OSError) as e:
            self.client.close()
            self.outcome('fail', f'{what}: {type(e).__name__}')
            return False, f'transfer error: {type(e).__name__}: {str(e)[:160]} (partial kept for resume)'
        finally:
            try:
                self.client.finish_stream(r)
            except Exception:
                pass

    def finish_file(self, path, last_modified=None):
        """sha256 the file and set its mtime from Last-Modified. Returns the hex digest."""
        h = hashlib.sha256()
        with open(path, 'rb') as f:
            for b in iter(lambda: f.read(1 << 20), b''):
                h.update(b)
        if last_modified:
            try:
                ts = email.utils.parsedate_to_datetime(last_modified).timestamp()
                os.utime(path, (ts, ts))
            except Exception:
                pass
        return h.hexdigest()

    def save_raw(self, path, data):
        """Write raw bytes; if a different version already exists, keep it with a timestamp suffix.
        Returns (sha256, changed)."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        sha = hashlib.sha256(data).hexdigest()
        if path.exists():
            old = hashlib.sha256(path.read_bytes()).hexdigest()
            if old == sha:
                return sha, False
            stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
            os.replace(path, path.with_name(f'{path.stem}.{stamp}{path.suffix}'))
        write_atomic(path, data)
        return sha, True

    def save_anomaly(self, body, url, msg):
        d = self.state / 'anomalies'
        d.mkdir(exist_ok=True)
        name = d / f'{datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")}.bin'
        if body is not None:
            name.write_bytes(body if isinstance(body, bytes) else str(body).encode())
        (name.with_suffix('.txt')).write_text(f'{url}\n{msg}\n', encoding='utf-8')
        return name


def _range_total(r):
    m = re.search(r'/(\d+)\s*$', r.header('Content-Range', '') or '')
    return int(m.group(1)) if m else None


def write_atomic(path, data):
    path = Path(path)
    tmp = path.with_name(path.name + '.tmp')
    with open(tmp, 'wb') as f:
        f.write(data if isinstance(data, bytes) else data.encode('utf-8'))
    os.replace(tmp, path)


# ---------------------------------------------------------------- the adapter interface

class Site:
    """Subclass in <name>.py. Only the methods marked SITE need writing; the rest have defaults."""
    NAME = 'site'                  # SITE: package name; tmux session, ledger file
    BASE = 'https://example.org'   # SITE
    HOSTS = ('example.org',)       # SITE: every host a request may go to (CDNs included)
    METHODS = ('GET', 'HEAD')      # add 'POST' only if the site needs it
    COOKIES = None                 # e.g. 'cookies.txt' for a logged-in site (Netscape export)
    DELAY = (2.9, 3.1)             # seconds between requests, from the end of the previous one
    BLOCKED = (403, 451)
    BUSY = (429, 500, 502, 503, 504, 507, 508, 509)
    WAF = (409,)
    COMMANDS = ()                  # extra long-running modes, e.g. ('size',) -> method cmd_size(self, run)

    def add_args(self, ap):
        """Extra command-line options."""

    def classify(self, r):
        """Map a response to None/'ok' | 'blocked' | 'busy' | 'waf' | 'session' | 'banned'.
        Override to detect logged-out pages, ban messages or soft errors served as 200."""
        if r.status in self.WAF:
            return 'waf'
        if r.status in self.BLOCKED:
            return 'blocked'
        if r.status in self.BUSY:
            return 'busy'
        return None

    def health_url(self):
        return self.BASE + '/'

    def preflight(self, run, check):
        """SITE: a few live requests that prove every assumption the run depends on.
        Call check(condition, message) for each; any False fails preflight."""
        raise NotImplementedError

    def seed(self, run):
        """SITE: put the initial work items into run.ledger (from a seed file, an index page, a dump...)."""
        raise NotImplementedError

    def process(self, run, item):
        """SITE: handle one ledger row: fetch, parse, store, set its status, add discovered items.
        Raise Anomaly for anything unrecognised (fail-closed)."""
        raise NotImplementedError

    def order(self):
        """Kinds in processing order; items of earlier kinds are done first. None = ledger order."""
        return None

    def verify(self, run, gate):
        """SITE: completeness gates; call gate(name, passed, detail)."""

    def export(self, run):
        """SITE: write derived outputs (JSON, SQLite views) from the ledger and stored raw data."""

    def status_extra(self, ledger):
        """Extra status lines (offline; gets the Ledger, no network)."""
        return []


# ---------------------------------------------------------------- commands

def common_args(ap, site):
    ap.add_argument('cmd', choices=['preflight', 'seed', 'run', 'status', 'verify', 'export', *site.COMMANDS])
    ap.add_argument('--limit', type=int, default=0, help='run: stop after N items (pilot)')
    ap.add_argument('--pick', action='append', default=[], help='run: only this item id (repeatable; pilot of chosen edge cases)')
    ap.add_argument('--kind', help='run: only items of this kind')
    ap.add_argument('--retry', action='store_true', help='run: also retry items that ended in error')
    ap.add_argument('--delay-min', type=float, default=site.DELAY[0])
    ap.add_argument('--delay-max', type=float, default=site.DELAY[1])
    ap.add_argument('--max-tries', type=int, default=3, help='attempts per item across runs before status=error')
    ap.add_argument('--max-blocked', type=int, default=5, help='consecutive 403/451 before exit 4')
    ap.add_argument('--heal-after', type=int, default=5, help='consecutive network failures before pause-and-probe')
    ap.add_argument('--backoff', default='120,300,900', help='seconds to wait after the 1st, 2nd, 3rd overload reply in a row')
    ap.add_argument('--pause', type=int, default=1800, help='seconds between health probes while unhealthy')
    ap.add_argument('--max-pause', type=int, default=12 * 3600, help='give up (exit 6) after this long unhealthy')
    ap.add_argument('--health-seconds', type=float, default=10, help='a probe slower than this counts as unhealthy')
    ap.add_argument('--reserve-gb', type=float, default=2.0, help='stop (exit 8) before free space drops below this')
    ap.add_argument('--timeout', type=float, default=60, help='socket timeout per connect/read')
    ap.add_argument('--deadline', type=int, default=180, help='hard limit in seconds for one page request')


def main(site, argv=None, root=None):
    root = Path(root or os.environ.get('SCRAPER_ROOT') or Path(sys.argv[0]).resolve().parent)
    ap = argparse.ArgumentParser(description=(sys.modules[type(site).__module__].__doc__ or ''),
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    common_args(ap, site)
    site.add_args(ap)
    a = ap.parse_args(argv)
    site.args = a
    if a.cmd == 'status':
        return cmd_status(site, root)
    run = Run(site, a, root)

    def term(*_):
        run.stopping = True
    signal.signal(signal.SIGTERM, term)
    code = 'done'
    try:
        builtin = {'preflight': cmd_preflight, 'seed': cmd_seed, 'run': cmd_run,
                   'verify': cmd_verify, 'export': cmd_export}
        if a.cmd in builtin:
            builtin[a.cmd](site, run)
        else:
            getattr(site, f'cmd_{a.cmd}')(run)
    except (Stop, KeyboardInterrupt):
        try:
            (root / 'STOP').unlink()
        except FileNotFoundError:
            pass
        code, msg = 'stopped', 'stop requested (STOP file, Ctrl-C or SIGTERM); ./run.sh resumes'
    except Die as e:
        code, msg = e.code, e.msg
    except PrivacyAbort as e:
        code, msg = 'privacy', f'privacy guard refused a request: {e}. Nothing identifying was sent; fix the code'
    except Anomaly as e:
        p = run.save_anomaly(e.body, e.url, str(e))
        code, msg = 'anomaly', f'{e} (saved {p.relative_to(root)}); fix the parser, then ./run.sh resumes'
    finally:
        run.client.close()
    if code != 'done':
        run.log(f'STOP [{EXIT[code]} {code}] {msg}')
        run.ledger.event('stop', f'{code}: {msg}')
    return EXIT[code]


def cmd_preflight(site, run):
    flag = run.state / 'PREFLIGHT_OK'
    flag.unlink(missing_ok=True)
    failed = []

    def check(cond, msg):
        run.log(f'  [{"ok" if cond else "FAIL"}] {msg}')
        if not cond:
            failed.append(msg)
        return cond

    age = (datetime.now(timezone.utc) - datetime.fromisoformat(HEADERS_DATE).replace(tzinfo=timezone.utc)).days
    if age > 180:
        run.log(f'  [warn] browser header set is {age} days old (Chrome {CHROME_MAJOR}); update core.py CHROME_MAJOR')
    check(shutil.disk_usage(run.root).free > run.a.reserve_gb * 1e9, f'free space above the {run.a.reserve_gb:g} GB reserve')
    run.log(f'preflight {site.NAME} (core {CORE_VERSION})')
    site.preflight(run, check)
    if failed:
        raise Die('preflight', f'{len(failed)} check(s) failed: ' + '; '.join(failed))
    flag.write_text(now() + '\n')
    run.log(f'preflight passed ({run.client.n} requests); wrote _state/PREFLIGHT_OK')


def cmd_seed(site, run):
    before = run.ledger.db.execute('select count(*) from items').fetchone()[0]
    site.seed(run)
    after = run.ledger.db.execute('select count(*) from items').fetchone()[0]
    run.ledger.meta('seeded_at', now())
    run.log(f'seed: {after - before} new items ({after} total)')


def cmd_run(site, run):
    if not run.ledger.meta('seeded_at'):
        cmd_seed(site, run)
    statuses = ('todo', 'error') if run.a.retry else ('todo',)
    if run.a.retry:
        run.ledger.db.execute("update items set status='todo', tries=0 where status='error'")
        run.ledger.db.commit()
    n = 0
    picking = bool(run.a.pick)
    run.log(f'run started (core {CORE_VERSION}, delay {run.a.delay_min}-{run.a.delay_max} s)')
    while True:
        if picking:
            unknown = [i for i in run.a.pick if run.ledger.get(i) is None]
            if unknown:
                raise Die('config', f'--pick: unknown item id(s): {", ".join(unknown)}')
            rows = [r for r in (run.ledger.get(i) for i in run.a.pick) if r['status'] not in TERMINAL]
        else:
            rows = []
            for kind in (site.order() or [run.a.kind]):
                if run.a.kind and kind and kind != run.a.kind:
                    continue
                rows = run.ledger.pending(kind or run.a.kind, statuses, limit=50)
                if rows:
                    break
        if not rows:
            break
        progressed = False
        for row in rows:
            run.check_stop()
            try:
                site.process(run, row)
            except Anomaly as e:
                if e.url == '':
                    e.url = row['url'] or row['id']
                raise
            after = run.ledger.get(row['id'])
            if after['status'] != row['status'] or after['tries'] != row['tries'] or after['updated'] != row['updated']:
                progressed = True
            n += 1
            if run.a.limit and n >= run.a.limit:
                run.log(f'--limit {run.a.limit} reached')
                return
        if picking:
            run.a.pick = [i for i in run.a.pick if run.ledger.get(i)['status'] not in TERMINAL]
            if not progressed or not run.a.pick:
                break
        elif not progressed:
            raise Die('config', 'process() left a batch of items unchanged; the adapter must set a status or call run.bump()')
    run.log(f'run finished: {n} items processed, {run.client.n} requests')
    for line in status_lines(run.ledger, run.root):
        run.log('  ' + line)


def cmd_verify(site, run):
    results = []

    def gate(name, passed, detail=''):
        results.append((name, passed, detail))
        run.log(f'  [{"PASS" if passed else "FAIL"}] {name}: {detail}')

    pending = run.ledger.db.execute(
        f'select count(*) from items where status not in ({",".join("?" * len(TERMINAL))})', TERMINAL).fetchone()[0]
    gate('all items terminal', pending == 0, f'{pending} not in a terminal status')
    site.verify(run, gate)
    meta = run.root / '_meta'
    meta.mkdir(exist_ok=True)
    write_atomic(meta / f'gates.{site.NAME}.txt',
                 f'# {site.NAME} gates, {now()}, core {CORE_VERSION}\n'
                 + ''.join(f'{"PASS" if p else "FAIL"}\t{n}\t{d}\n' for n, p, d in results))
    if not all(p for _, p, _ in results):
        raise Die('config', 'one or more gates failed (see _meta/gates.*.txt)')


def cmd_export(site, run):
    site.export(run)


def status_lines(ledger, root):
    out = []
    rows = ledger.counts()
    by_kind = {}
    for r in rows:
        by_kind.setdefault(r['kind'], []).append(r)
    for kind, rs in by_kind.items():
        tot = sum(r['n'] for r in rs)
        parts = ', '.join(f'{r["status"]} {r["n"]}' for r in rs)
        size = sum(r['bytes'] or 0 for r in rs if r['status'] == 'done')
        out.append(f'{kind}: {tot} ({parts}){"  done " + human(size) if size else ""}')
    hour = ledger.db.execute("select count(*) from items where done_at >= strftime('%Y-%m-%dT%H:%M:%SZ','now','-1 hour')").fetchone()[0]
    todo = ledger.db.execute(f'select count(*) from items where status not in ({",".join("?" * len(TERMINAL))})', TERMINAL).fetchone()[0]
    eta = f', ETA ~{todo / hour:.1f} h at that rate' if hour else ''
    out.append(f'last hour: {hour} items done; {todo} still to do{eta}')
    out.append(f'free space: {human(shutil.disk_usage(root).free)}')
    return out


def cmd_status(site, root):
    db = Path(root) / '_state' / f'{site.NAME}.sqlite'
    if not db.exists():
        print('no ledger yet (nothing has run here)')
        return 0
    led = Ledger(db)
    print(f'{site.NAME}: core {led.meta("core_version")}, seeded {led.meta("seeded_at") or "no"}, '
          f'preflight {"ok" if (Path(root) / "_state/PREFLIGHT_OK").exists() else "not passed"}')
    for line in status_lines(led, root):
        print(line)
    for line in site.status_extra(led):
        print(line)
    return 0
