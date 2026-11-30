"""Read-only connection helper for knowledge audits (no writes, no credentials printed).

Reads the world/character database endpoint from a worldserver.conf on disk,
opens a connection with ``SET SESSION TRANSACTION READ ONLY`` and a statement
time cap, and refuses any statement that is not a SELECT/SHOW.

    from realm_ro import connect
    q = connect(r'C:/Azerothcore-Install/configs/worldserver.conf', 'world')
    rows = q('SELECT COUNT(*) AS n FROM updates')
"""
import re
from pathlib import Path

_SAFE = re.compile(r'^\s*(?:\(?\s*SELECT|SHOW)\b', re.I)


def endpoint(conf_path, which='world'):
    key = {'world': 'WorldDatabaseInfo', 'characters': 'CharacterDatabaseInfo'}[which]
    text = Path(conf_path).read_text(encoding='utf-8', errors='replace')
    m = re.search(rf'^\s*{key}\s*=\s*"([^"]+)"', text, re.M)
    if not m:
        raise SystemExit(f'{key} not found in {conf_path}')
    host, port, user, password, database = m.group(1).split(';')
    return dict(host=host, port=int(port), user=user, password=password, database=database)


def connect(conf_path, which='world', timeout_ms=3000):
    import mysql.connector
    conn = mysql.connector.connect(connection_timeout=3, autocommit=True, **endpoint(conf_path, which))
    cur = conn.cursor()
    cur.execute('SET SESSION TRANSACTION READ ONLY')
    cur.execute(f'SET SESSION MAX_EXECUTION_TIME = {int(timeout_ms)}')
    cur.close()

    def query(sql, params=()):
        if not _SAFE.match(sql):
            raise ValueError('read-only helper: SELECT/SHOW only')
        cur = conn.cursor(dictionary=True)
        try:
            cur.execute(sql, params)
            return cur.fetchall()
        finally:
            cur.close()
    query.conn = conn
    query.database = endpoint(conf_path, which)['database']
    return query


class Reader:
    """Duck-types chatter_knowledge.WorldReader over a read-only helper connection."""

    def __init__(self, query):
        self._q = query
        self.queries = 0
        self.ms = []

    def query(self, sql, params=(), deadline=None):
        import time
        started = time.perf_counter()
        rows = self._q(sql, params)
        self.ms.append(round((time.perf_counter() - started) * 1000, 1))
        self.queries += 1
        return rows

    def revision(self):
        row = self._q('SELECT COUNT(*) AS n, MAX(timestamp) AS t FROM updates')[0]
        return f"{row['n']}:{row['t']}"

    def close(self):
        pass
