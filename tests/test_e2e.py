#!/usr/bin/env python3
"""Offline end-to-end test suite for geni. No network: everything goes to fake_site.

    python3 tests/test_e2e.py

Covers:
  - Happy path: preflight, root discovery, ancestors, max-family pagination, side branches,
    batched profiles/unions, automatic batch split on 403/404, merged_into target fetch,
    deduplicated media across profiles, mugshot Range resume + Last-Modified mtime,
    external document source_url skipped cleanly, verify G1-G5, export JSON + GEDCOM 5.5.1 + SHA256SUMS
  - Two-stage expansion (Decision #1): --side-gens 1 -> expand --side-gens all -> incremental fetch
  - /ancestors 403 -> automatic /immediate-family upward fallback
  - OAuth: Desktop flow auth, PKCE flow auth, automatic rotating refresh_token on 401, plain token 401 -> exit 3
  - Generic contract: wire checks (Bearer only on www.geni.com, never on media hosts; no identity;
    exact Chrome header order), exit codes 2/3/4/5/6/8/9/10, heal recovery, STOP mid-download resume,
    --pick, --deadline
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from email.utils import formatdate
from pathlib import Path

PKG = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PKG))
sys.path.insert(0, str(PKG / 'tests'))
import core                     # noqa: E402
import geni                     # noqa: E402
from fake_site import FakeSite  # noqa: E402

ENGINE = PKG / 'geni.py'
SITE = geni.Site()
HOST = 'www.geni.com'
MEDIA_HOST = 'media.geni.com'
PHOTO_HOST = 'photos.geni.com'
FAST = ['--delay-min', '0', '--delay-max', '0', '--backoff', '0,0,0', '--pause', '1', '--max-pause', '3',
        '--heal-after', '2', '--reserve-gb', '0']

# ---------------------------------------------------------------- SITE: realistic Geni API fixture
LM = formatdate(1600000000, usegmt=True)
MUG_100 = b'\xff\xd8\xff\xe0' + os.urandom(260_000)   # JPEG magic, large enough for drop_after & STOP
PHOTO_1 = b'\xff\xd8\xff\xe1' + os.urandom(40_000)
DOC_1 = b'%PDF-1.7\n' + os.urandom(30_000)

JSON_HDR = [
    ('Content-Type', 'application/json; charset=utf-8'),
    ('X-API-Rate-Limit', '40'),
    ('X-API-Rate-Remaining', '35'),
    ('X-API-Rate-Window', '10'),
]


def jroute(obj, status=200, gzip=True, **kw):
    return {
        'status': status,
        'body': json.dumps(obj, ensure_ascii=False).encode('utf-8'),
        'headers': list(JSON_HDR),
        'gzip': gzip,
        **kw,
    }


PROFILES = {
    'profile-100': {
        'id': 'profile-100', 'guid': '6000000000000000100', 'first_name': 'Self', 'last_name': 'Sample',
        'gender': 'male', 'is_alive': True, 'public': False, 'big_tree': True,
        'profile_url': 'https://www.geni.com/profile/index/6000000000000000100',
        'unions': ['union-10'],
        'mugshot_urls': {
            'large': f'https://{PHOTO_HOST}/p13/aa/bb/mug100_large.jpg?hash=abc123',
            'thumb': f'https://{PHOTO_HOST}/p13/aa/bb/mug100_t2.jpg?hash=abc123',
        },
        'photos_updated_at': '1700000000',
    },
    'profile-200': {
        'id': 'profile-200', 'guid': '6000000000000000200', 'first_name': 'Father', 'last_name': 'Sample',
        'gender': 'male', 'is_alive': False, 'public': True,
        'birth': {'date': {'year': 1955, 'month': 4, 'day': 12}, 'location': {'city': 'Munich', 'country': 'Germany', 'latitude': 48.1351, 'longitude': 11.582}},
        'death': {'date': {'year': 2010, 'circa': True}, 'location': {'city': 'Zurich', 'country': 'Switzerland'}},
        'cause_of_death': 'Natural causes',
        'occupation': 'Engineer',
        'about_me': 'Lived in Munich and Zurich.\nLoved archival records.',
        'detail_strings': {'de': {'about_me': 'Lebte in München und Zürich.'}},
        'names': {'de': {'first_name': 'Vater', 'last_name': 'Beispiel'}},
        'events': [{'name': 'Graduation', 'date': {'year': 1978}, 'location': {'city': 'Munich'}}],
        'unions': ['union-10', 'union-20'],
        'photos_updated_at': '1700000001',
        'documents_updated_at': '1700000002',
    },
    'profile-201': {
        'id': 'profile-201', 'guid': '6000000000000000201', 'first_name': 'Mother', 'last_name': 'Sample',
        'maiden_name': 'Maiden', 'gender': 'female', 'is_alive': True, 'public': False,
        'unions': ['union-10'],
    },
    'profile-300': {
        'id': 'profile-300', 'guid': '6000000000000000300', 'first_name': 'Grandpa', 'last_name': 'Sample',
        'gender': 'male', 'is_alive': False, 'public': True,
        'birth': {'date': {'range': 'between', 'year': 1920, 'end_year': 1922}},
        'unions': ['union-20', 'union-30'],
    },
    'profile-400': {  # discovered via max_family page 2
        'id': 'profile-400', 'guid': '6000000000000000400', 'first_name': 'Cousin', 'last_name': 'Sample',
        'gender': 'female', 'is_alive': True, 'public': False,
        'merged_into': 'profile-401',
        'unions': [],
    },
    'profile-401': {  # discovered via merged_into from profile-400
        'id': 'profile-401', 'guid': '6000000000000000401', 'first_name': 'CousinCanonical', 'last_name': 'Sample',
        'gender': 'female', 'is_alive': True, 'public': False,
        'unions': [],
    },
    'profile-500': {  # sibling of Father (side branch at gen 1)
        'id': 'profile-500', 'guid': '6000000000000000500', 'first_name': 'Uncle', 'last_name': 'Sample',
        'gender': 'male', 'is_alive': True, 'public': True,
        'unions': ['union-20'],
    },
    'profile-600': {  # sibling of Grandpa (only discovered after `expand --side-gens all`!)
        'id': 'profile-600', 'guid': '6000000000000000600', 'first_name': 'GreatAunt', 'last_name': 'Sample',
        'gender': 'female', 'is_alive': False, 'public': True,
        'unions': ['union-30'],
    },
}

UNIONS = {
    'union-10': {
        'id': 'union-10', 'partners': ['profile-200', 'profile-201'],
        'children': ['profile-100'], 'adopted_children': ['profile-100'],
        'marriage': {'date': {'year': 1982, 'month': 6, 'day': 5}, 'location': {'city': 'Munich'}},
        'status': 'spouse',
    },
    'union-20': {
        'id': 'union-20', 'partners': ['profile-300'],
        'children': ['profile-200', 'profile-500'],
        'status': 'spouse',
    },
    'union-30': {
        'id': 'union-30', 'partners': [],
        'children': ['profile-300', 'profile-600'],
        'status': 'spouse',
    },
}


class GeniFakeSite(FakeSite):
    """Dynamic Geni API responder built on FakeSite so batched ?ids=... works for any batch size."""

    def __init__(self, *, ancestors_403=False, deny_profile='profile-999', require_token='STUB_TOK_1',
                 rotate_refresh=False, anomaly_root=False):
        self.ancestors_403 = ancestors_403
        self.deny_profile = deny_profile
        self.valid_token = require_token
        self.rotate_refresh = rotate_refresh
        self.refresh_count = 0
        self.anomaly_root = anomaly_root
        self.slow_mug = 0.0
        self.drop_mug_once = True
        self.override_once_seq = {}
        super().__init__(self._build_static_routes())
        self._patch_handler()

    def _build_static_routes(self):
        return {
            (HOST, '/robots.txt'): {'body': b'User-agent: *\nDisallow: /api/\n', 'headers': [('Content-Type', 'text/plain')]},
            (PHOTO_HOST, '/p13/aa/bb/mug100_large.jpg?hash=abc123'): {
                'body': MUG_100, 'ranges': True,
                'headers': [('Content-Type', 'image/jpeg'), ('Last-Modified', LM)],
                'drop_after': 50_000,
            },
            (MEDIA_HOST, '/p13/cc/dd/family_original.jpg?hash=xyz'): {
                'body': PHOTO_1, 'ranges': True,
                'headers': [('Content-Type', 'image/jpeg')],
            },
            (MEDIA_HOST, '/p13/cc/dd/missing_photo.jpg'): {'status': 404},
            (MEDIA_HOST, '/p13/ee/ff/parish_record.pdf?hash=doc1'): {
                'body': DOC_1, 'ranges': True,
                'headers': [('Content-Type', 'application/pdf')],
            },
        }

    def _dynamic_route(self, host, path, method, headers):
        import urllib.parse
        if host != HOST:
            return None
        u = urllib.parse.urlsplit(path)
        p = u.path
        qs = urllib.parse.parse_qs(u.query)

        # OAuth token endpoint
        if p == '/platform/oauth/request_token' and method == 'POST':
            self.refresh_count += 1
            new_tok = f'STUB_TOK_{self.refresh_count + 1}'
            new_ref = f'STUB_REF_{self.refresh_count + 1}'
            self.valid_token = new_tok
            return jroute({'access_token': new_tok, 'refresh_token': new_ref, 'expires_in': 3600})

        if not p.startswith('/api/'):
            return None

        # Check sequence overrides (e.g. 503 heal recovery)
        if p in self.override_once_seq and self.override_once_seq[p]:
            st = self.override_once_seq[p].pop(0)
            return {'status': st, 'body': b'temporarily unavailable'}

        # Auth check
        auth = headers.get('Authorization', '')
        if auth != f'Bearer {self.valid_token}':
            return jroute({'message': 'You must have an access token in order to call this API'}, status=401)

        if p == '/api/user':
            return jroute({'account_type': 'basic', 'name': 'Test Account'})

        if p == '/api/profile' and 'ids' not in qs:
            if self.anomaly_root:
                return jroute({'unexpected_shape': True})
            return jroute(PROFILES['profile-100'])

        if p == '/api/profile' and 'ids' in qs:
            req_ids = [geni.norm_id(x, 'profile') for x in qs['ids'][0].split(',')]
            if self.deny_profile in req_ids:
                return jroute({'error': {'type': 'ApiException', 'message': 'Access denied'}}, status=403)
            res = [PROFILES[x] for x in req_ids if x in PROFILES]
            return jroute({'results': res})

        if p.startswith('/api/profile-') and p.count('/') == 2:
            pid = p.split('/')[-1]
            if pid == self.deny_profile:
                return jroute({'error': {'type': 'ApiException', 'message': 'Access denied'}}, status=403)
            if pid in PROFILES:
                return jroute(PROFILES[pid])
            return jroute({'error': {'message': 'Not found'}}, status=404)

        if p.endswith('/ancestors'):
            pid = p.split('/')[2]
            if self.ancestors_403:
                return jroute({'error': {'type': 'ApiException', 'message': 'Ancestors endpoint restricted'}}, status=403)
            if pid == 'profile-100':
                # Include profile-999 (private) to test batch split on 403!
                return jroute({
                    'focus': 'profile-100',
                    'nodes': {
                        'profile-100': {'id': 'profile-100', 'edges': {'union-10': {'rel': 'child'}}},
                        'profile-200': {'id': 'profile-200', 'edges': {'union-10': {'rel': 'partner'}, 'union-20': {'rel': 'child'}}},
                        'profile-201': {'id': 'profile-201', 'edges': {'union-10': {'rel': 'partner'}}},
                        'profile-300': {'id': 'profile-300', 'edges': {'union-20': {'rel': 'partner'}}},
                        'union-10': {'id': 'union-10', 'partners': ['profile-200', 'profile-201'], 'children': ['profile-100']},
                        'union-20': {'id': 'union-20', 'partners': ['profile-300'], 'children': ['profile-200']},
                    },
                })
            return jroute({'focus': pid, 'nodes': {pid: {'id': pid}}})

        if p.endswith('/immediate-family'):
            pid = p.split('/')[2]
            if pid == 'profile-100':
                return jroute({
                    'focus': 'profile-100',
                    'nodes': {
                        'profile-100': {'id': 'profile-100', 'edges': [{'rel': 'child', 'union': 'union-10'}]},
                        'profile-200': {'id': 'profile-200', 'edges': [{'rel': 'partner', 'union': 'union-10'}]},
                        'profile-201': {'id': 'profile-201', 'edges': [{'rel': 'partner', 'union': 'union-10'}]},
                        'union-10': {'id': 'union-10', 'partners': ['profile-200', 'profile-201'], 'children': ['profile-100']},
                    },
                })
            if pid == 'profile-200':
                return jroute({
                    'focus': 'profile-200',
                    'nodes': {
                        'profile-200': {'id': 'profile-200', 'edges': {'union-20': {'rel': 'child'}, 'union-10': {'rel': 'partner'}}},
                        'profile-300': {'id': 'profile-300', 'edges': {'union-20': {'rel': 'partner'}}},
                        'profile-500': {'id': 'profile-500', 'edges': {'union-20': {'rel': 'child'}}},
                        'union-20': {'id': 'union-20', 'partners': ['profile-300'], 'children': ['profile-200', 'profile-500']},
                    },
                })
            if pid == 'profile-201':
                return jroute({'focus': 'profile-201', 'nodes': {'profile-201': {'id': 'profile-201'}}})
            if pid == 'profile-300':
                return jroute({
                    'focus': 'profile-300',
                    'nodes': {
                        'profile-300': {'id': 'profile-300', 'edges': {'union-30': {'rel': 'child'}, 'union-20': {'rel': 'partner'}}},
                        'profile-600': {'id': 'profile-600', 'edges': {'union-30': {'rel': 'child'}}},
                        'union-30': {'id': 'union-30', 'partners': [], 'children': ['profile-300', 'profile-600']},
                    },
                })
            return jroute({'focus': pid, 'nodes': {pid: {'id': pid}}})

        if p == '/api/user/max-family':
            page = int((qs.get('page') or ['1'])[0])
            if page == 1:
                return jroute({
                    'page': 1,
                    'next_page': f'https://{HOST}/api/user/max-family?page=2',
                    'results': [{'id': 'profile-100'}, {'id': self.deny_profile}],
                })
            return jroute({'page': 2, 'results': [{'id': 'profile-400'}]})

        if p == '/api/union' and 'ids' in qs:
            req_ids = [geni.norm_id(x, 'union') for x in qs['ids'][0].split(',')]
            res = [UNIONS[x] for x in req_ids if x in UNIONS]
            return jroute({'results': res})

        if p.startswith('/api/union-'):
            uid = p.split('/')[-1]
            if uid in UNIONS:
                return jroute(UNIONS[uid])
            return jroute({'error': {'message': 'Not found'}}, status=404)

        if p.endswith('/photos'):
            pid = p.split('/')[2]
            if pid == 'profile-100':
                # Single-item unwrapped response (live Geni API quirk caught in pilot!)
                return jroute({
                    'id': 'photo-1', 'title': 'Family Portrait', 'description': 'Summer 1985',
                    'content_type': 'image/jpeg', 'tags': ['profile-100', 'profile-200'],
                    'sizes': {'original': f'https://{MEDIA_HOST}/p13/cc/dd/family_original.jpg?hash=xyz'},
                })
            if pid == 'profile-200':
                # Multi-item wrapped response: photo-1 duplicated + photo-missing 404
                return jroute({
                    'page': 1,
                    'results': [
                        {
                            'id': 'photo-1', 'title': 'Family Portrait', 'description': 'Summer 1985',
                            'content_type': 'image/jpeg', 'tags': ['profile-100', 'profile-200'],
                            'sizes': {'original': f'https://{MEDIA_HOST}/p13/cc/dd/family_original.jpg?hash=xyz'},
                        },
                        {
                            'id': 'photo-missing', 'title': 'Gone Photo',
                            'sizes': {'large': f'https://{MEDIA_HOST}/p13/cc/dd/missing_photo.jpg'},
                        },
                    ],
                })
            return jroute({'page': 1, 'results': []})

        if p.endswith('/documents'):
            pid = p.split('/')[2]
            if pid == 'profile-200':
                return jroute({
                    'page': 1,
                    'results': [
                        {
                            'id': 'document-1', 'title': 'Parish Birth Record', 'attribution': 'National Archives',
                            'description': 'Scanned birth entry', 'content_type': 'application/pdf',
                            'tags': ['profile-200'],
                            'sizes': {'original': f'https://{MEDIA_HOST}/p13/ee/ff/parish_record.pdf?hash=doc1'},
                        },
                        {
                            'id': 'document-ext', 'title': 'External Link Only',
                            'source_url': 'https://archive.example.org/record/123.pdf',
                            'tags': ['profile-200'],
                        },
                    ],
                })
            return jroute({'page': 1, 'results': []})

        if p.endswith('/videos'):
            return jroute({'page': 1, 'results': []})

        return None

    def _patch_handler(self):
        orig_cls = self.server.RequestHandlerClass
        gself = self

        class DynH(orig_cls):
            def handle_one(self, head_only=False):
                host = (self.headers.get('Host') or '').split(':')[0]
                if not gself.override:
                    dyn = gself._dynamic_route(host, self.path, self.command, self.headers)
                    if dyn is not None:
                        gself.routes[(host, self.path)] = dyn
                    if host == PHOTO_HOST and 'mug100' in self.path:
                        r = gself.routes.get((host, self.path))
                        if r:
                            r['slow'] = gself.slow_mug
                            if not gself.drop_mug_once:
                                r.pop('drop_after', None)
                return super().handle_one(head_only=head_only)

        self.server.RequestHandlerClass = DynH


# ---------------------------------------------------------------- test harness
results = []


def check(name, cond, detail=''):
    results.append(bool(cond))
    print(f'{"PASS" if cond else "FAIL"}  {name}{"  -- " + str(detail)[-500:] if detail and not cond else ""}')


def sandbox(with_token='STUB_TOK_1'):
    d = Path(tempfile.mkdtemp(prefix='geni-test-'))
    if with_token:
        p = d / 'token.txt'
        p.write_text(with_token + '\n', encoding='utf-8')
        os.chmod(p, 0o600)
    return d


def run_cli(root, site, *args, env=None, wait=True):
    e = dict(os.environ, SCRAPER_ROOT=str(root), **(env or {}))
    if site is not None:
        e['SCRAPER_TEST_ADDR'] = site.addr
    cmd = [sys.executable, str(ENGINE), *args]
    if not wait:
        return subprocess.Popen(cmd, env=e, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    p = subprocess.run(cmd, env=e, capture_output=True, text=True, timeout=120)
    return p.returncode, p.stdout + p.stderr


def ledger(root):
    return core.Ledger(root / '_state' / 'geni.sqlite')


def wire(reqs):
    toks = core.identity_tokens()
    leaked = [r for r in reqs for t in toks if t.encode() in r.lower()]
    check('wire: no local identity string in any request', not leaked)
    bad = [w for r in reqs for w in core.FORBIDDEN if w.encode() in r.split(b'\r\n', 1)[1].lower()]
    check('wire: no forbidden word in any header block', not bad, bad[:3])
    ok = True
    bearer_on_cdn = False
    for r in reqs:
        lines = r.decode('latin-1').split('\r\n')
        hdrs = [l.split(':', 1) for l in lines[1:] if ':' in l]
        names = [k for k, _ in hdrs]
        host = next((v.strip() for k, v in hdrs if k == 'Host'), '')
        if host != HOST and any(k == 'Authorization' for k, _ in hdrs):
            bearer_on_cdn = True
        prof = next((p for p in core.PROFILES.values() if names[:len(p)] == [k for k, _ in p]), None)
        ok &= prof is not None and all(n in core.EXTRA_OK for n in names[len(prof):])
    check('wire: every request matches a Chrome profile in exact order', ok and len(reqs) > 0)
    check('wire: Authorization header never sent to media CDN hosts', not bearer_on_cdn)
    check('wire: Host first, stock Chrome User-Agent', all(
        r.split(b'\r\n')[1].startswith(b'Host: ') and b'User-Agent: Mozilla/5.0 (Windows NT 10.0' in r for r in reqs
    ))


# ---------------------------------------------------------------- tests

def test_happy_path_and_expand():
    root = sandbox()
    with GeniFakeSite() as s:
        code, out = run_cli(root, s, 'preflight', *FAST)
        check('preflight passes', code == 0 and (root / '_state/PREFLIGHT_OK').exists(), out[-600:])

        # Run 1: --side-gens 1 (gets Uncle profile-500, NOT GreatAunt profile-600 yet!)
        code, out = run_cli(root, s, 'run', *FAST, '--side-gens', '1')
        check('run 1 (--side-gens 1) exits 0', code == 0, out[-800:])
        L = ledger(root)
        check('root, parents, grandpa, uncle, cousin + merged target saved',
              all((root / 'raw/profiles' / f'{p}.json').exists()
                  for p in ('profile-100', 'profile-200', 'profile-201', 'profile-300', 'profile-400', 'profile-401', 'profile-500')))
        check('profile-600 (gen 2 side) NOT fetched yet before expand',
              not (root / 'raw/profiles/profile-600.json').exists())
        check('isolated 403 profile-999 marked denied after batch split',
              L.get('profile_batch:single:profile-999')['status'] == 'denied')
        check('mugshot resumed byte-identical after drop_after',
              (root / 'out/media/mugshots/profile-100__mug100_large.jpg').read_bytes() == MUG_100)
        check('mugshot mtime from Last-Modified',
              int((root / 'out/media/mugshots/profile-100__mug100_large.jpg').stat().st_mtime) == 1600000000)
        check('deduplicated photo-1 downloaded once and byte-identical',
              (root / 'out/media/photos/photo-1__family_original.jpg').read_bytes() == PHOTO_1
              and s.hits.get((MEDIA_HOST, '/p13/cc/dd/family_original.jpg?hash=xyz'), 0) == 1)
        check('missing photo-missing marked missing (404 non-fatal)',
              L.get('mfile:photos:photo-missing')['status'] == 'missing')
        check('document-1 PDF downloaded byte-identical',
              (root / 'out/media/documents/document-1__parish_record.pdf').read_bytes() == DOC_1)
        check('external document-ext skipped cleanly',
              L.get('mfile:documents:document-ext')['status'] == 'skipped')
        check('no .part files left', not list(root.rglob('*.part')))

        code, out = run_cli(root, s, 'verify', *FAST)
        check('verify G1-G5 pass', code == 0 and (root / '_meta/gates.geni.txt').exists(), out[-600:])
        code, out = run_cli(root, s, 'export', *FAST)
        check('export exits 0', code == 0, out[-400:])

        tree = json.loads((root / 'out/geni-tree.json').read_text(encoding='utf-8'))
        ged = (root / 'out/geni-tree.ged').read_text(encoding='utf-8')
        check('export JSON has 7 profiles, 3 unions (incl. profile-300 union-30)', tree['stats']['profiles'] == 7 and tree['stats']['unions'] == 3, tree['stats'])
        check('GEDCOM 5.5.1 has INDI, FAM, OBJE, SOUR, PEDI adopted, ABT, BET, MAP, NOTE',
              all(x in ged for x in ('2 VERS 5.5.1', '1 CHAR UTF-8', '2 PEDI adopted', 'ABT 2010',
                                     'BET 1920 AND 1922', '3 MAP\n4 LATI N48.135100', 'Lebte in München und Zürich.',
                                     '1 FILE media/photos/photo-1__family_original.jpg', '1 AUTH National Archives')))
        check('SHA256SUMS written and matches geni-tree.ged',
              hashlib.sha256(ged.encode('utf-8')).hexdigest() in (root / '_meta/SHA256SUMS').read_text())

        code, out = run_cli(root, s, 'status')
        check('status works offline with graph summary', code == 0 and 'direct ancestors' in out, out[-400:])

        # Re-run fetches nothing
        n = len(s.requests)
        code, out = run_cli(root, s, 'run', *FAST)
        check('re-run fetches nothing new', code == 0 and len(s.requests) == n, f'+{len(s.requests) - n} reqs')

        # Run 2 (Decision #1): expand --side-gens all -> adds GreatAunt profile-600 + union-30 incrementally!
        code, out = run_cli(root, s, 'expand', '--side-gens', 'all', *FAST)
        check('expand --side-gens all queues remaining ancestor side items', code == 0 and 'new ancestor' in out, out)
        hits_p200_before = sum(1 for r in s.requests if b'/api/profile-200/immediate-family' in r)
        code, out = run_cli(root, s, 'run', *FAST)
        hits_p200_after = sum(1 for r in s.requests if b'/api/profile-200/immediate-family' in r)
        check('run 2 fetches profile-600 & union-30 without re-fetching profile-200',
              code == 0 and (root / 'raw/profiles/profile-600.json').exists()
              and (root / 'raw/unions/union-30.json').exists()
              and hits_p200_after == hits_p200_before, out[-600:])
        code, out = run_cli(root, s, 'verify', *FAST)
        check('verify passes after expand', code == 0, out[-400:])
        code, out = run_cli(root, s, 'export', *FAST)
        tree2 = json.loads((root / 'out/geni-tree.json').read_text(encoding='utf-8'))
        check('export after expand has 8 profiles & 3 unions',
              tree2['stats']['profiles'] == 8 and tree2['stats']['unions'] == 3, tree2['stats'])

        wire(s.requests)
    shutil.rmtree(root)


def test_ancestors_403_fallback():
    root = sandbox()
    with GeniFakeSite(ancestors_403=True) as s:
        code, out = run_cli(root, s, 'preflight', *FAST)
        check('preflight passes when /ancestors returns 403 (uses fallback)', code == 0, out[-400:])
        code, out = run_cli(root, s, 'run', *FAST, '--side-gens', '0', '--no-max-family')
        check('ancestors 403 fallback walks upward to grandpa profile-300',
              code == 0 and (root / 'raw/profiles/profile-300.json').exists()
              and ledger(root).meta('ancestors_fallback') == '1', out[-600:])
        # Expanding side-gens all after fallback walk must reuse cached raw/immediate/* with 0 immediate-family HTTP calls
        imm_before = sum(1 for r in s.requests if b'/immediate-family' in r)
        code, out = run_cli(root, s, 'expand', '--side-gens', 'all', *FAST)
        code2, out2 = run_cli(root, s, 'run', *FAST, '--no-max-family')
        imm_after = sum(1 for r in s.requests if b'/immediate-family' in r)
        check('expand after fallback reuses cached raw/immediate with 0 extra immediate-family calls',
              code == 0 and code2 == 0 and (root / 'raw/profiles/profile-600.json').exists() and imm_after == imm_before,
              f'imm calls {imm_before}->{imm_after}: {out2[-400:]}')
    shutil.rmtree(root)


def test_auth_and_refresh():
    # 1. Desktop flow auth
    root = sandbox(with_token=None)
    code, out = run_cli(
        root, None, 'auth', '--client-id', 'APPKEY123',
        '--token-url', 'https://www.geni.com/platform/oauth/auth_success#access_token=MY_DESK_TOK&expires_in=86400',
    )
    check('auth Desktop flow extracts token into 0600 token.txt',
          code == 0 and (root / 'token.txt').read_text().strip() == 'MY_DESK_TOK'
          and (root / 'token.txt').stat().st_mode & 0o777 == 0o600, out)
    shutil.rmtree(root)

    # 2. PKCE flow + automatic rotating refresh on 401
    root = sandbox(with_token=None)
    with GeniFakeSite(require_token='INITIAL_EXPIRED') as s:
        code, out = run_cli(
            root, s, 'auth', '--pkce', '--client-id', 'APPKEY123', '--client-secret', 'APPSEC',
            '--code', 'http://127.0.0.1:8765/callback?code=AUTH_CODE_XYZ&state=abc', *FAST,
        )
        oa = json.loads((root / 'oauth.json').read_text(encoding='utf-8')) if (root / 'oauth.json').exists() else {}
        check('auth --pkce writes oauth.json (0600) with access_token + refresh_token',
              code == 0 and oa.get('access_token') == 'STUB_TOK_2' and oa.get('refresh_token') == 'STUB_REF_2'
              and (root / 'oauth.json').stat().st_mode & 0o777 == 0o600, out)

        # Expire the server-side token to force a 401 -> automatic rotating refresh!
        s.valid_token = 'EXPIRED_ON_SERVER'
        code, out = run_cli(root, s, 'preflight', *FAST)
        oa2 = json.loads((root / 'oauth.json').read_text(encoding='utf-8'))
        check('401 auto-refreshes and atomically rotates refresh_token',
              code == 0 and oa2.get('access_token') == 'STUB_TOK_3' and oa2.get('refresh_token') == 'STUB_REF_3',
              out[-500:])
    shutil.rmtree(root)

    # 3. Plain token.txt 401 -> exit 3 (session)
    root = sandbox(with_token='WRONG_TOKEN')
    with GeniFakeSite(require_token='RIGHT_TOKEN') as s:
        code, out = run_cli(root, s, 'run', *FAST)
        check('plain token.txt 401 -> exit 3 (session)', code == 3, f'got {code}: {out[-300:]}')
    shutil.rmtree(root)


def test_exit(name, override, code_want, extra=()):
    root = sandbox()
    with GeniFakeSite() as s:
        s.override = override
        code, out = run_cli(root, s, 'run', *FAST, *extra)
        check(f'{name} -> exit {code_want}', code == code_want, f'got {code}: {out[-400:]}')
        check(f'{name}: STOP line logged', f'STOP [{code_want} ' in (root / '_state/logs/fetch.log').read_text())
    shutil.rmtree(root)


def test_privacy():
    root = sandbox()
    with GeniFakeSite() as s:
        code, out = run_cli(root, s, 'run', *FAST, env={'EMAIL': f'someone@{HOST}'})
        check('identity string in request -> exit 9', code == 9, f'got {code}: {out[-300:]}')
        check('privacy: nothing reached the server', len(s.requests) == 0, len(s.requests))
    shutil.rmtree(root)


def test_heal_recovers():
    root = sandbox()
    with GeniFakeSite() as s:
        s.override_once_seq['/api/profile'] = [503, 503]
        code, out = run_cli(root, s, 'run', *FAST, '--side-gens', '0', '--no-max-family')
        check('two 503 overload replies, then healthy -> run completes', code == 0, out[-400:])
    shutil.rmtree(root)


def test_stop_resume():
    root = sandbox()
    with GeniFakeSite() as s:
        s.drop_mug_once = False
        s.slow_mug = 0.08
        p = run_cli(root, s, 'run', *FAST, '--side-gens', '0', '--no-max-family', wait=False)
        part = root / 'out/media/mugshots/profile-100__mug100_large.jpg.part'
        t0 = time.time()
        while time.time() - t0 < 30 and not (part.exists() and part.stat().st_size > 0):
            time.sleep(0.05)
        (root / 'STOP').touch()
        out = p.communicate(timeout=60)[0]
        check('STOP mid-download -> exit 2', p.returncode == 2, out[-400:])
        check('STOP keeps the .part file', part.exists())
        check('STOP file removed on exit', not (root / 'STOP').exists())
        s.slow_mug = 0.0
        code, out = run_cli(root, s, 'run', *FAST, '--side-gens', '0', '--no-max-family')
        check('resume after STOP completes', code == 0, out[-400:])
        dest = root / 'out/media/mugshots/profile-100__mug100_large.jpg'
        check('resumed file byte-identical', dest.exists() and dest.read_bytes() == MUG_100)
    shutil.rmtree(root)


def test_disk_reserve():
    root = sandbox()
    with GeniFakeSite() as s:
        args = list(FAST)
        args[args.index('--reserve-gb') + 1] = '1000000'
        code, out = run_cli(root, s, 'run', *args)
        check('disk reserve -> exit 8', code == 8, f'got {code}: {out[-300:]}')
    shutil.rmtree(root)


def test_anomaly():
    root = sandbox()
    with GeniFakeSite(anomaly_root=True) as s:
        code, out = run_cli(root, s, 'run', *FAST)
        check('unrecognised API shape -> exit 10', code == 10, f'got {code}: {out[-300:]}')
        check('anomaly saved in _state/anomalies/', any((root / '_state/anomalies').glob('*.bin')))
    shutil.rmtree(root)


def test_pick():
    root = sandbox()
    with GeniFakeSite() as s:
        run_cli(root, s, 'seed', *FAST)
        code, out = run_cli(root, s, 'run', *FAST, '--pick', 'root')
        L = ledger(root)
        check('--pick processes only the chosen item',
              code == 0 and L.get('root')['status'] == 'done' and L.get('max_family:1')['status'] == 'todo', out[-300:])
        code, out = run_cli(root, s, 'run', *FAST, '--pick', 'no-such-id')
        check('--pick unknown id -> exit 1', code == 1)
    shutil.rmtree(root)


def test_deadline():
    root = sandbox()
    with GeniFakeSite() as s:
        # Inject a dripping /api/profile response
        orig_dyn = s._dynamic_route

        def dripping(host, path, method, headers):
            if host == HOST and path.startswith('/api/profile?fields='):
                return {'body': b'{"id":"profile-100","pad":"' + b'x' * 400_000 + b'"}', 'headers': list(JSON_HDR), 'slow': 0.5}
            return orig_dyn(host, path, method, headers)

        s._dynamic_route = dripping
        t0 = time.time()
        code, out = run_cli(root, s, 'run', *FAST, '--deadline', '1', '--max-tries', '1', '--kind', 'root')
        log = (root / '_state/logs/fetch.log').read_text()
        check('dripping API response hits --deadline (TimeoutError)',
              'TimeoutError' in log and time.time() - t0 < 60 and ledger(root).get('root')['status'] == 'error',
              f'code {code}: {log[-400:]}')
    shutil.rmtree(root)


def test_gedcom_polish():
    sys.path.insert(0, str(PKG))
    import geni as gm

    # 1. Literal '@' escaping and non-space CONC boundary wrapping + UTF-8 byte ceiling
    long_note = ('Sample biographical note text ' * 12) + 'contact@example.com ' + ('@ ' * 3) + ('äöüßé' * 50)
    lines = gm.ged_lines(1, 'NOTE', long_note)
    check('ged_lines escapes all literal @ as @@',
          all('@' not in l.split(' ', 2)[2].replace('@@', '') for l in lines if len(l.split(' ', 2)) == 3), lines)
    check('ged_lines keeps every line <= 255 UTF-8 bytes',
          all(len(l.encode('utf-8')) <= 255 for l in lines), [len(l.encode('utf-8')) for l in lines])
    bad_conc = [
        (lines[i - 1][-10:], lines[i][:20])
        for i in range(1, len(lines))
        if lines[i].startswith('2 CONC ') and (lines[i][7] == ' ' or lines[i - 1].endswith(' '))
    ]
    check('ged_lines CONC never splits at a space boundary', not bad_conc, bad_conc)
    # Reassemble and verify lossless round-trip
    reassembled = ''.join(l.split(' ', 2)[2] for l in lines).replace('@@', '@')
    check('ged_lines lossless round-trip', reassembled == long_note)

    # 2. NAME slash sanitization
    n1 = gm._ged_name_line('Clara /Klara/', '')
    n2 = gm._ged_name_line('[Old/Alt] Anna', 'Müller')
    check('NAME sanitizes literal / inside given name', n1 == 'Clara |Klara| //' and n1.count('/') == 2, n1)
    check('NAME keeps exact 2 slashes with surname', n2 == '[Old|Alt] Anna /Müller/' and n2.count('/') == 2, n2)

    # 3. Date edge cases (month_error & yearless -> GEDCOM 5.5.1 DATE_PHRASE)
    check('standard date unchanged', gm.ged_date({'year': 1986, 'month': 4, 'day': 3}) == '3 APR 1986')
    check('yearless date wrapped as DATE_PHRASE', gm.ged_date({'month': 4, 'day': 3}) == '(3 APR)')
    check('circa yearless date wrapped as DATE_PHRASE',
          gm.ged_date({'month': 10, 'day': 10, 'circa': True}) == '(ABT 10 OCT)')
    bad_m = gm.ged_date({'year': 1986, 'month': 31, 'day': 10})
    check('out-of-range month preserved as DATE_PHRASE',
          bad_m == '(1986; raw month=31 day=10)', bad_m)


if __name__ == '__main__':
    test_gedcom_polish()
    test_happy_path_and_expand()
    test_ancestors_403_fallback()
    test_auth_and_refresh()
    test_exit('403 non-JSON streak', 403, 4, ['--max-blocked', '2'])
    test_exit('WAF 409', 409, 5)
    test_exit('server down past --max-pause', 503, 6)
    test_privacy()
    test_heal_recovers()
    test_stop_resume()
    test_disk_reserve()
    test_anomaly()
    test_pick()
    test_deadline()
    print(f'\n{sum(results)}/{len(results)} checks passed')
    sys.exit(0 if all(results) else 1)
