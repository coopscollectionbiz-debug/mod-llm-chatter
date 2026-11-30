"""A bot's whisper replies and Guild lines never reach Party prompts (overnight immersion pass).

get_recent_bot_messages feeds the "recently said" anti-repetition list in Party
idle prompts (chatter_group.py). It used to read every channel, so a private
whisper reply ("your secret is safe") was pasted into a Party prompt.
The MySQL case runs only against the disposable instance (CHATTER_TEST_MYSQL_PORT=3337).
"""

import os
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from chatter_db import get_recent_bot_messages  # noqa: E402

SCHEMA = 'chatter2_private_lines_fixture'


class _Cursor:
    def __init__(self):
        self.sql = ''

    def execute(self, sql, params=()):
        self.sql = sql

    def fetchall(self):
        return []


class _DB:
    def __init__(self):
        self.last = _Cursor()

    def cursor(self, dictionary=False):
        return self.last


def test_query_excludes_whisper_and_guild_but_keeps_unlabelled_rows():
    db = _DB()
    get_recent_bot_messages(db, 7)
    sql = ' '.join(db.last.sql.split())
    assert "(channel IS NULL OR channel NOT IN ('whisper', 'guild'))" in sql


def test_against_disposable_mysql():
    if os.environ.get('CHATTER_TEST_MYSQL_PORT') != '3337':
        pytest.skip('disposable MySQL on loopback port 3337 required')
    import mysql.connector
    with mysql.connector.connect(host='127.0.0.1', port=3337, user='root') as db, db.cursor() as cursor:
        cursor.execute(f'CREATE DATABASE IF NOT EXISTS {SCHEMA}')
    try:
        with mysql.connector.connect(host='127.0.0.1', port=3337, user='root', database=SCHEMA) as db:
            cursor = db.cursor()
            cursor.execute('DROP TABLE IF EXISTS llm_chatter_messages')
            cursor.execute('CREATE TABLE llm_chatter_messages (id INT AUTO_INCREMENT PRIMARY KEY, bot_guid INT, '
                           'message TEXT, channel VARCHAR(16) NULL, delivered TINYINT, delivered_at DATETIME)')
            rows = [('party line', 'party'), ('your secret is safe with me', 'whisper'), ('guild hello', 'guild'),
                    ('general line', 'general'), ('say line', 'say'), ('unlabelled line', None)]
            cursor.executemany('INSERT INTO llm_chatter_messages (bot_guid, message, channel, delivered, delivered_at) '
                               'VALUES (7, %s, %s, 1, NOW())', rows)
            db.commit()
            got = set(get_recent_bot_messages(db, 7))
        assert got == {'party line', 'general line', 'say line', 'unlabelled line'}
    finally:
        with mysql.connector.connect(host='127.0.0.1', port=3337, user='root') as db, db.cursor() as cursor:
            cursor.execute(f'DROP DATABASE IF EXISTS {SCHEMA}')
