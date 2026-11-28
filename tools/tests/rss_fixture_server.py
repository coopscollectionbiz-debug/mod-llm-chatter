"""Loopback RSS fixture server for staging and pipeline checks (synthetic items only).

Serves feeds from a scenario JSON that the test rewrites between polls:
  {"feeds": {"/wow.xml": {"mode": "ok"|"500"|"malformed"|"slow"|"html"|"304",
                         "title": "...", "items": [{"title", "link", "summary", "age_hours", "source"}]}}}
Every request is logged (path, mode, status) without item text.

Usage: python rss_fixture_server.py --port 11480 --scenario <file.json>
"""

import argparse
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading
import time
from xml.sax.saxutils import escape

SCENARIO = {'path': None}
LOG = []
_lock = threading.Lock()


def render(feed, now=None):
    now = now or datetime.now(timezone.utc)
    items = []
    for item in feed.get('items', []):
        date = format_datetime(now - timedelta(hours=float(item.get('age_hours', 1))))
        items.append(
            f"<item><title>{escape(item['title'])}</title><link>{escape(item.get('link', ''))}</link>"
            f"<description>{escape(item.get('summary', ''))}</description><pubDate>{date}</pubDate>"
            + (f"<source>{escape(item['source'])}</source>" if item.get('source') else '') + '</item>')
    return (f'<?xml version="1.0"?><rss version="2.0"><channel><title>{escape(feed.get("title", "Fixture"))}'
            f'</title>{"".join(items)}</channel></rss>').encode('utf-8')


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        scenario = json.loads(Path(SCENARIO['path']).read_text(encoding='utf-8'))
        feed = scenario.get('feeds', {}).get(self.path.split('?')[0])
        mode = (feed or {}).get('mode', 'ok') if feed else 'missing'
        status, body, ctype = 200, b'', 'application/rss+xml'
        if mode == 'missing':
            status, body = 404, b'not found'
        elif mode == '500':
            status, body = 500, b'server error'
        elif mode == '304':
            status = 304
        elif mode == 'malformed':
            body = b'<rss><channel><item><title>broken'
        elif mode == 'html':
            body, ctype = b'<html><body>article</body></html>', 'text/html'
        elif mode == 'slow':
            time.sleep(float(feed.get('delay', 8)))
            body = render(feed)
        else:
            body = render(feed)
        with _lock:
            LOG.append({'ts': time.time(), 'path': self.path.split('?')[0], 'mode': mode, 'status': status})
        print('fixture', json.dumps(LOG[-1]), flush=True)
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        if body:
            try:
                self.wfile.write(body)
            except OSError:
                pass


def serve(port, scenario):
    SCENARIO['path'] = str(scenario)
    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=11480)
    parser.add_argument('--scenario', required=True)
    args = parser.parse_args()
    SCENARIO['path'] = args.scenario
    ThreadingHTTPServer(('127.0.0.1', args.port), Handler).serve_forever()


if __name__ == '__main__':
    main()
