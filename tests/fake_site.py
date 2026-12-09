"""Local stand-in for the target site (offline test harness; binds 127.0.0.1 only).

Routes are keyed by (host, path_with_query). Build them from the saved recon bytes so the parser
is tested against what the site really sends, then add edge cases. A route is a dict:

  body       bytes (default b'')
  status     int (default 200)
  headers    list of (name, value) added to the response
  gzip       True: compress when the request accepts gzip
  ranges     True: honour Range requests (206/416), send Accept-Ranges
  redirect   URL for a 302
  sequence   list of statuses served on successive hits before falling back to `status`
  drop_after int: send this many body bytes, then cut the connection (once)
  slow       seconds to sleep per 64 KB chunk (gives STOP a chance mid-download)

FakeSite.override = 403 (or 409, 503, ...) answers every request with that status.
FakeSite.requests collects the raw request head bytes for wire-level checks.
"""

import gzip
import http.server
import socketserver
import threading
import time


class FakeSite:
    def __init__(self, routes):
        self.routes = routes
        self.requests = []
        self.hits = {}
        self.override = None
        self.dropped = set()
        site = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *a):
                pass

            def handle_one(self, head_only=False):
                raw = self.requestline + '\r\n' + ''.join(f'{k}: {v}\r\n' for k, v in self.headers.items())
                site.requests.append(raw.encode('latin-1', 'replace'))
                host = (self.headers.get('Host') or '').split(':')[0]
                key = (host, self.path)
                n = site.hits[key] = site.hits.get(key, 0) + 1
                if site.override:
                    return self.reply(site.override, b'override', head_only=head_only)
                r = site.routes.get(key)
                if r is None:
                    return self.reply(404, b'not found', head_only=head_only)
                seq = r.get('sequence') or []
                status = seq[n - 1] if n <= len(seq) else r.get('status', 200)
                if r.get('redirect') and status == 200:
                    return self.reply(302, b'', [('Location', r['redirect'])], head_only)
                body = r.get('body', b'')
                hdrs = list(r.get('headers', []))
                if status != 200:
                    return self.reply(status, body, hdrs, head_only)
                if r.get('ranges'):
                    hdrs.append(('Accept-Ranges', 'bytes'))
                    rng = self.headers.get('Range')
                    if rng and rng.startswith('bytes='):
                        lo, _, hi = rng[6:].partition('-')
                        start = int(lo or 0)
                        end = min(int(hi), len(body) - 1) if hi.strip() else len(body) - 1
                        if start >= len(body):
                            return self.reply(416, b'', hdrs + [('Content-Range', f'bytes */{len(body)}')], head_only)
                        hdrs.append(('Content-Range', f'bytes {start}-{end}/{len(body)}'))
                        return self.reply(206, body[start:end + 1], hdrs, head_only, r, key)
                if r.get('gzip') and 'gzip' in (self.headers.get('Accept-Encoding') or ''):
                    body = gzip.compress(body)
                    hdrs.append(('Content-Encoding', 'gzip'))
                return self.reply(200, body, hdrs, head_only, r, key)

            def reply(self, status, body, hdrs=(), head_only=False, route=None, key=None):
                self.send_response(status)
                for k, v in hdrs:
                    self.send_header(k, v)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                if head_only:
                    return
                route = route or {}
                drop = route.get('drop_after')
                if drop is not None and key not in site.dropped:
                    site.dropped.add(key)
                    self.wfile.write(body[:drop])
                    self.wfile.flush()
                    self.close_connection = True
                    self.connection.shutdown(2)
                    return
                slow = route.get('slow')
                for i in range(0, len(body), 65536):
                    self.wfile.write(body[i:i + 65536])
                    if slow:
                        self.wfile.flush()
                        time.sleep(slow)

            def do_GET(self):
                self.handle_one()

            def do_HEAD(self):
                self.handle_one(head_only=True)

            def do_POST(self):
                n = int(self.headers.get('Content-Length') or 0)
                self.rfile.read(n)
                self.handle_one()

        class S(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self.server = S(('127.0.0.1', 0), H)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *a):
        self.server.shutdown()
        self.server.server_close()

    @property
    def addr(self):
        return f'127.0.0.1:{self.port}'
