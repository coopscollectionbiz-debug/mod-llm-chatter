"""Loopback metering proxy for authorised real-provider staging runs.

The staging bridge points ``OPENAI_BASE_URL`` here; each Chat Completions
request is forwarded unchanged to the real endpoint with the caller's own
Authorization header. The proxy:

- enforces a hard request cap (``--max-requests``); later requests get a 429
  that the bridge treats as an ordinary provider failure;
- writes one content-free line per request to stdout: model, token field,
  reasoning effort, temperature, status, latency, usage and finish reason.
  Prompts, replies and headers are never logged.

Usage: python metering_proxy.py --port 11479 --max-requests 80
"""

import argparse
import json
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM = 'https://api.openai.com/v1'
_lock = threading.Lock()
_count = {'n': 0}
MAX_REQUESTS = 0


class MeteringHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def _send(self, status, body, content_type='application/json'):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send(404, b'{"error": "metering proxy forwards chat completions only"}')

    def do_POST(self):
        length = int(self.headers.get('Content-Length', '0'))
        if self.path != '/v1/chat/completions' or not 0 < length <= 500_000:
            self._send(400, b'{"error": "invalid request"}')
            return
        raw = self.rfile.read(length)
        request = json.loads(raw)
        with _lock:
            _count['n'] += 1
            number = _count['n']
        record = {
            'n': number, 'ts': time.strftime('%H:%M:%S'), 'model': request.get('model'),
            'token_field': 'max_completion_tokens' if 'max_completion_tokens' in request
            else 'max_tokens' if 'max_tokens' in request else '-',
            'token_cap': request.get('max_completion_tokens', request.get('max_tokens')),
            'reasoning_effort': request.get('reasoning_effort', '-'),
            'temperature': request.get('temperature', '-'),
            'response_format': (request.get('response_format') or {}).get('type', '-'),
            'roles': [m.get('role') for m in request.get('messages', [])],
        }
        if number > MAX_REQUESTS:
            record.update(status=429, capped=True)
            print('meter', json.dumps(record), flush=True)
            self._send(429, json.dumps({'error': {'message': 'metering proxy request cap reached',
                                                  'type': 'rate_limit', 'code': 'cap'}}).encode())
            return
        upstream = urllib.request.Request(
            UPSTREAM + '/chat/completions', data=raw, method='POST',
            headers={'Content-Type': 'application/json',
                     'Authorization': self.headers.get('Authorization', '')})
        started = time.monotonic()
        try:
            with urllib.request.urlopen(upstream, timeout=60) as response:
                status, body = response.status, response.read()
        except urllib.error.HTTPError as error:
            status, body = error.code, error.read()
        except Exception as error:  # network failure: report as a gateway error
            status, body = 502, json.dumps({'error': {'message': type(error).__name__}}).encode()
        record.update(status=status, ms=round((time.monotonic() - started) * 1000))
        try:
            payload = json.loads(body)
            usage = payload.get('usage') or {}
            record.update(
                prompt_tokens=usage.get('prompt_tokens'), completion_tokens=usage.get('completion_tokens'),
                reasoning_tokens=(usage.get('completion_tokens_details') or {}).get('reasoning_tokens'),
                finish_reason=((payload.get('choices') or [{}])[0]).get('finish_reason'),
                chars=len((((payload.get('choices') or [{}])[0].get('message') or {}).get('content') or '')),
                error=(payload.get('error') or {}).get('code') if status >= 400 else None)
        except Exception:
            record['unparsed'] = True
        print('meter', json.dumps(record), flush=True)
        self._send(status, body)


def main():
    global MAX_REQUESTS
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=11479)
    parser.add_argument('--max-requests', type=int, required=True)
    args = parser.parse_args()
    MAX_REQUESTS = args.max_requests
    ThreadingHTTPServer(('127.0.0.1', args.port), MeteringHandler).serve_forever()


if __name__ == '__main__':
    main()
