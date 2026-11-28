#!/usr/bin/env python3
"""Staging-only bridge launcher: RSS feeds are fetched from the loopback fixture server.

Everything in the bridge is unchanged except two RSS fetch seams:
chatter_rss.fetch_feed's DNS resolver returns a public documentation-free
address (the production address policy still checks it) and its connector
dials 127.0.0.1:<RSS_FIXTURE_PORT>. The real HTTP client, status, size,
content-type, parsing, freshness, dedup, selection and prompt code all run.

Usage: RSS_FIXTURE_PORT=11480 python rss_staging_bridge.py --config <bridge.conf>
"""

from contextlib import contextmanager
import http.client
import os
from pathlib import Path
import socket
import sys

TOOLS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(TOOLS))
PORT = int(os.environ.get('RSS_FIXTURE_PORT', '11480'))

import chatter_rss  # noqa: E402


def resolver(host, port, timeout):
    return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('93.184.216.34', port))]


@contextmanager
def connector(scheme, host, port, addresses, timeout):
    connection = http.client.HTTPConnection('127.0.0.1', PORT, timeout=timeout)
    try:
        yield connection
    finally:
        connection.close()


chatter_rss.fetch_feed.__kwdefaults__['resolver'] = resolver
chatter_rss.fetch_feed.__kwdefaults__['connector'] = connector

if __name__ == '__main__':
    os.chdir(TOOLS)
    sys.argv = [str(TOOLS / 'llm_chatter_bridge.py')] + sys.argv[1:]
    import llm_chatter_bridge  # noqa: E402
    llm_chatter_bridge.main()
