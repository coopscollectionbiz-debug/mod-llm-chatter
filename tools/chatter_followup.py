"""One grounded follow-up turn (Chatter 2.0, Party and whisper replies).

When a reply was built from a record that leaves an obvious next question, the
record's subject is kept for one turn of the same asker in the same audience:

- a quest starter or turn-in NPC: "where is he?" / "where are they?" gets that
  NPC's configured spawn zone (approximate, as the original record said);
- a route with no known start: "stormwind" completes the original route.

Bounds:
- keyed by (channel, audience scope, asker), so another player, another group,
  zone or whisper pair never inherits it;
- expires after ``TTL`` seconds;
- used at most once, and dropped by any other line (a topic change);
- carries server_data only, re-derived from the original records. An old
  model reply or a remembered player statement never becomes evidence here.
In-process only; nothing is stored in a database.
"""

import re
import threading
import time

from chatter_evidence import Evidence

TTL = 120.0
_state = {}
_lock = threading.Lock()

LOCATION_FOLLOWUP = re.compile(
    r"^\W*(?:and |ok |so )?(?:where(?:'s| is| are|s)?|wheres) (?:he|she|they|them|him|her|that guy|that npc|"
    r"that one|it)\b|\bwhere (?:can|do) i find (?:him|her|them)\b|^\W*where at\??\W*$", re.I)
_MAX_ROUTE_REPLY_WORDS = 6


def reset():
    with _lock:
        _state.clear()


def _key(channel, asker):
    try:
        from chatter_surfaces import current_scope
        _, scope = current_scope()
    except Exception:
        scope = ''
    if not scope or not asker:
        return None            # no audience binding: never carry anything
    return (str(channel), scope, str(asker).casefold())


def remember(channel, asker, found, now=None):
    """Keep the subject of this turn's records, if they leave a natural follow-up."""
    key = _key(channel, asker)
    if key is None:
        return
    subject = None
    for e in found or ():
        if e.source != 'server_data':
            continue
        if e.kind == 'quest' and e.status in ('found', 'ambiguous'):
            for role in ('started_by', 'turn_in_to'):
                npcs = [n for n in e.facts.get(role) or [] if isinstance(n, dict) and n.get('type') == 'npc']
                if len(npcs) == 1:
                    subject = {'type': 'npc', 'name': npcs[0].get('name', ''), 'zone': npcs[0].get('spawn_zone', ''),
                               'quest': e.facts.get('title', '')}
                    break
        elif e.kind == 'route' and e.facts.get('from') == 'unknown':
            subject = {'type': 'route', 'to': e.facts.get('to', ''), 'town': e.facts.get('town', '')}
        if subject:
            break
    with _lock:
        if subject:
            _state[key] = dict(subject, at=time.time() if now is None else now)
        else:
            _state.pop(key, None)


def resolve(channel, asker, message, intents=(), now=None):
    """Evidence for a follow-up of the kept subject, or []. Consumes the subject either way."""
    key = _key(channel, asker)
    if key is None:
        return []
    with _lock:
        entry = _state.pop(key, None)
    now = time.time() if now is None else now
    if not entry or now - entry['at'] > TTL or intents:
        return []               # nothing kept, expired, or the player asked something new
    text = str(message or '')
    if entry['type'] == 'npc' and LOCATION_FOLLOWUP.search(text):
        facts = {'followup': 'location', 'npc': entry['name'], 'from_quest': entry['quest'],
                 'spawn_zone': entry['zone'] or 'not recorded'}
        return [Evidence(kind='quest', source='server_data', status='found' if entry['zone'] else 'partial',
                         facts=facts, captured_at=entry['at'],
                         note='the NPC from the quest just discussed; the zone is approximate (configured spawn); '
                              'no landmark or position is known')]
    if entry['type'] == 'route' and len(text.split()) <= _MAX_ROUTE_REPLY_WORDS:
        from chatter_geography import NAMES, _NAME_TO_ZONE, mentions, route_evidence
        named = {z for z, _, _ in mentions(text)}
        destination = next((z for z, n in NAMES.items() if n == entry['to']), 0)
        if len(named) == 1 and destination:
            origin = named.pop()
            asked = next((k for k, v in _NAME_TO_ZONE.items() if NAMES.get(v) == entry['town']), '') \
                if entry.get('town') else ''
            records = route_evidence(origin, destination, entry['town'].casefold() if entry.get('town') else asked)
            for record in records:
                record.facts['followup'] = 'route'
            return records
    return []
