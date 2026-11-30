"""World events running right now, from the server's own event calendar.

The worldserver mirrors its in-memory active game event list into
``llm_chatter_active_events`` (characters DB): a snapshot at startup, then a
row added or removed by the GameEventScript start/stop hooks. ``game_event``
in the world DB supplies the names. Holiday start times are rescheduled by the
core from client data at startup, so the calendar table alone cannot say what
is running; the mirrored list can.

Only player-facing events are reported: holidays (``holiday`` != 0) and the
named fairs, fishing contests and similar (``_NAMED``).
"""

import re
import threading
import time

from chatter_evidence import Evidence

_NAMED = re.compile(r"darkmoon|fishing|extravaganza|derby|fireworks|arena tournament|gurubashi|harvest|"
                    r"pilgrim|brewfest|hallow|winter veil|lunar|noblegarden|children|midsummer|day of the dead|"
                    r"love is in the air|pirates' day", re.I)
_TTL = 60.0
_cache = {'at': 0.0, 'value': None}
_lock = threading.Lock()


class MirrorNotFresh(Exception):
    """The mirror cannot establish current state: never initialised, or its
    liveness row (event_id 0) is older than FRESH_SECONDS."""


# The worldserver rewrites the liveness row every 60 s (LLMChatterWorld.cpp).
FRESH_SECONDS = 180


def mirror_state(rows):
    """'fresh' / 'uninitialized' / 'stale' from the table's rows (with db_now)."""
    marker = next((r for r in rows if int(r['event_id']) == 0), None)
    if marker is None:
        return 'uninitialized'
    age = (marker['db_now'] - marker['started_at']).total_seconds()
    return 'fresh' if age <= FRESH_SECONDS else 'stale'


def active_events(char_reader, world_reader, deadline=None):
    """[(event id, description, holiday id)] for player-facing events active now.

    Raises MirrorNotFresh when the mirror cannot say what is running (a missing
    table raises the database error). An empty list is a fresh snapshot."""
    now = time.monotonic()
    with _lock:
        if _cache['value'] is not None and now - _cache['at'] < _TTL:
            return _cache['value']
    rows = char_reader.query('SELECT event_id, started_at, NOW() AS db_now FROM llm_chatter_active_events '
                             'ORDER BY event_id LIMIT 200', (), deadline)
    state = mirror_state(rows)
    if state != 'fresh':
        raise MirrorNotFresh(state)
    ids = [int(r['event_id']) for r in rows if int(r['event_id'])]
    events = []
    if ids:
        rows = world_reader.query('SELECT eventEntry, description, holiday FROM game_event WHERE eventEntry IN (%s)'
                                  % ','.join(str(i) for i in ids), (), deadline)
        for row in rows:
            name = str(row['description'] or '').strip()
            if name and (int(row['holiday'] or 0) or _NAMED.search(name)):
                events.append((int(row['eventEntry']), name, int(row['holiday'] or 0)))
    with _lock:
        _cache.update(at=now, value=events)
    return events


def reset():
    with _lock:
        _cache.update(at=0.0, value=None)


def _same(asked, name):
    a, n = asked.casefold(), name.casefold()
    return a in n or n.split(' (')[0] in a


def lookup_world_events(char_reader, world_reader, asked, deadline=None):
    """One public ``world_events`` record: what is on now, and whether the asked one is."""
    if char_reader is None:
        return [Evidence(kind='world_events', source='server_data', status='unavailable', facts={},
                         audience='public', note='event calendar not readable')]
    try:
        events = active_events(char_reader, world_reader, deadline)
    except MirrorNotFresh as exc:
        return [Evidence(kind='world_events', source='server_data', status='unavailable', facts={},
                         audience='public', note=f'event calendar {exc}: current state unknown')]
    names = [name for _, name, _ in events]
    facts = {'active_now': names[:6] or ['none']}
    if asked and asked != 'any':
        facts['asked'] = asked
        facts['asked_active'] = any(_same(asked, n) for n in names)
    return [Evidence(kind='world_events', source='server_data', status='found', facts=facts, audience='public',
                     note='live server event calendar; start and end dates are not included')]


def ambient_hint(char_reader, world_reader, deadline=None):
    """A short 'ongoing event' line for idle prompts, or ''."""
    try:
        events = active_events(char_reader, world_reader, deadline)
    except Exception:
        return ''
    if not events:
        return ''
    names = ', '.join(name for _, name, _ in events[:2])
    return f'Running on the server right now: {names}. You may mention it if it fits; never invent dates.'
