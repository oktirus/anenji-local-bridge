"""Local UI preview; proxies only known read endpoints, never starts bridge.py."""
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
import argparse
import os

ROOT = Path(__file__).resolve().parents[1] / 'app' / 'web'
BRIDGE = os.environ.get('BRIDGE_URL', 'http://127.0.0.1:8099')  # running bridge to read live data from
SAFE = {'/api/latest', '/api/outages', '/api/config', '/api/analytics',
        '/api/history', '/api/writes'}


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def do_GET(self):
        path = urlparse(self.path).path
        if path.startswith('/api/'):
            if path not in SAFE:
                self.send_error(403, 'Not allowed in local preview')
                return
            try:
                with urlopen(BRIDGE + self.path, timeout=20) as r:
                    body = r.read()
                    self.send_response(r.status)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(body)))
                    self.send_header('Cache-Control', 'no-store')
                    self.end_headers()
                    self.wfile.write(body)
            except (HTTPError, URLError, TimeoutError):
                self.send_error(502, 'Bridge unavailable')
            return
        if path in ('/', '/new/', '/new'):
            self.path = '/home.html'
        elif path.startswith('/new/'):
            self.path = self.path[4:]
        super().do_GET()

    def end_headers(self):
        self.send_header('Cache-Control', 'no-store')
        super().end_headers()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8132)
    args = parser.parse_args()
    print(f'Read-only preview http://127.0.0.1:{args.port}/new/', flush=True)
    ThreadingHTTPServer(('127.0.0.1', args.port), Handler).serve_forever()
