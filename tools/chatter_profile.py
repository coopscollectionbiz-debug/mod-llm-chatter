"""Character facts the server already has: the asking player and the speaking bot.

Read from the characters database through a read-only, time-capped reader
(chatter_knowledge.WorldReader on the characters schema), only when a turn
needs them, cached briefly. Nothing here runs on the world thread.

- asker: level, race, faction and discovered flight points (``taximask``) of
  the player who asked, for leveling advice and route safety. Flight points
  are the asker's own private data: their record is party/private audience.
- bot: the speaking bot's own level, race, class, zone and professions
  (``character_skills``), so a bot answers "what level are you?" or "do you
  have tailoring?" from its real character instead of inventing an alt.
- ``self_claim_reason``: a delivered line must not contradict that: a first
  person level that is not the bot's level, or "my alt"/"my main" (bots have
  one character), is dropped (chatter_db.insert_chat_message).
"""

import re
import threading
import time

from chatter_evidence import Evidence

ALLIANCE_RACES = {1, 3, 4, 7, 11, 12}   # 12: custom Worgen (worgoblin module), Alliance
HORDE_RACES = {2, 5, 6, 8, 9, 10}       # 9: Goblin
PROFESSIONS = {164: 'Blacksmithing', 165: 'Leatherworking', 171: 'Alchemy', 182: 'Herbalism', 186: 'Mining',
               197: 'Tailoring', 202: 'Engineering', 333: 'Enchanting', 393: 'Skinning', 755: 'Jewelcrafting',
               773: 'Inscription', 129: 'First Aid', 185: 'Cooking', 356: 'Fishing'}
_TTL = 60.0
_cache = {}
_lock = threading.Lock()


def faction_of(race):
    race = int(race or 0)
    return 'Alliance' if race in ALLIANCE_RACES else 'Horde' if race in HORDE_RACES else ''


def known_nodes(taximask):
    """Flight node ids set in a ``characters.taximask`` string (bit n-1 for node n)."""
    nodes = set()
    for index, part in enumerate(str(taximask or '').split()):
        try:
            value = int(part)
        except ValueError:
            continue
        for bit in range(32):
            if value >> bit & 1:
                nodes.add(index * 32 + bit + 1)
    return nodes


def _cached(key, loader):
    now = time.monotonic()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < _TTL:
            return hit[1]
    value = loader()
    with _lock:
        if len(_cache) > 512:
            _cache.clear()
        _cache[key] = (now, value)
    return value


def reset():
    with _lock:
        _cache.clear()


def asker_profile(reader, name, deadline=None):
    """{'name', 'level', 'race', 'faction', 'nodes'} for a player by name, or None."""
    if reader is None or not name:
        return None

    def load():
        rows = reader.query('SELECT guid, level, race, taximask FROM characters WHERE name = %s LIMIT 1',
                            (str(name)[:12],), deadline)
        if not rows:
            return None
        row = rows[0]
        return {'name': str(name), 'level': int(row['level'] or 0), 'race': int(row['race'] or 0),
                'faction': faction_of(row['race']), 'nodes': known_nodes(row.get('taximask'))}
    return _cached(('asker', str(name).casefold()), load)


def bot_profile(reader, guid, deadline=None):
    """The speaking bot's own character facts, or None."""
    if reader is None or not guid:
        return None

    def load():
        rows = reader.query('SELECT name, level, race, class, zone FROM characters WHERE guid = %s',
                            (int(guid),), deadline)
        if not rows:
            return None
        row = rows[0]
        skills = reader.query('SELECT skill, value, max FROM character_skills WHERE guid = %s AND skill IN (%s)'
                              % ('%s', ','.join(str(s) for s in PROFESSIONS)), (int(guid),), deadline)
        return {'guid': int(guid), 'name': row['name'], 'level': int(row['level'] or 0), 'race': int(row['race']),
                'class': int(row['class']), 'zone': int(row['zone'] or 0),
                'professions': [{'name': PROFESSIONS[int(s['skill'])], 'skill': int(s['value']), 'max': int(s['max'])}
                                for s in sorted(skills, key=lambda s: -int(s['value']))]}
    return _cached(('bot', int(guid)), load)


def self_evidence(profile):
    """A public record of the speaking bot's own character (level, class, professions)."""
    if not profile:
        return []
    from chatter_constants import CLASS_NAMES, RACE_NAMES
    from chatter_geography import NAMES
    facts = {'level': profile['level'], 'race': RACE_NAMES.get(profile['race'], ''),
             'class': CLASS_NAMES.get(profile['class'], ''), 'zone_now': NAMES.get(profile['zone'], ''),
             'professions': [f"{p['name']} {p['skill']}/{p['max']}" for p in profile['professions']] or ['none'],
             'alts': 'none: this is your only character'}
    return [Evidence(kind='self_profile', source='server_data', status='found', facts=facts, audience='public',
                     observer=int(profile['guid']),
                     note='your own character right now; do not claim other levels, professions or characters')]


# -- route safety and known flight points ----------------------------------------

def _node_zone(name):
    """Zone name a flight node belongs to, from its 'Town, Zone' name."""
    from chatter_geography import NAMES
    tail = name.rsplit(',', 1)[-1].strip().casefold()
    for zone in NAMES.values():
        z = zone.casefold()
        if z == tail or z.startswith(tail + ' ') or z.replace('the ', '') == tail:
            return zone
    return ''


def flight_plan(profile, start_zone, dest_zone):
    """Whether the asker can fly from ``start_zone`` to ``dest_zone`` (zone names).

    The core lets a player fly a multi-hop route only when every node on it is
    in their own taximask (TaxiHandler: ERR_TAXINOTVISITED otherwise), unless
    they are a taxi cheater. Playerbots' taxi cheat applies to bots, never to the
    human asker, so only the asker's taximask and faction count here. A node is
    usable when its flight master serves the asker's faction (TaxiNodes mounts).
    """
    from chatter_geography import CITY_PARENT, NAMES
    from chatter_taxi_data import NODES, PATHS, SIDES
    by_name = {v: k for k, v in NAMES.items()}

    def area(zone_name):
        # A capital's flight master is named after its parent zone ("Stormwind, Elwynn").
        zid = by_name.get(zone_name)
        return {zone_name, NAMES.get(CITY_PARENT.get(zid, zid), zone_name)}

    side = {'Alliance': 'A', 'Horde': 'H'}.get(profile.get('faction') or '', '')
    usable = {n for n in profile.get('nodes') or () if n in NODES and side and side in SIDES.get(n, '')}
    starts = sorted(n for n in usable if _node_zone(NODES[n][0]) in area(start_zone))
    ends = sorted(n for n in usable if _node_zone(NODES[n][0]) in area(dest_zone))
    plan = {'departure': [NODES[n][0] for n in starts] or ['none discovered'],
            'arrival': [NODES[n][0] for n in ends] or ['none discovered']}
    if not side:
        plan['can_fly'], plan['reason'] = False, 'asker faction unknown'
    elif not starts:
        plan['can_fly'], plan['reason'] = False, f'no discovered flight point in {start_zone}'
    elif not ends:
        plan['can_fly'], plan['reason'] = False, f'no discovered flight point in {dest_zone}'
    else:
        edges = {}
        for a, b in PATHS:
            if a in usable and b in usable:
                edges.setdefault(a, set()).add(b)
        # Breadth-first over discovered nodes only.
        seen = {n: [n] for n in starts}
        queue = list(starts)
        route = None
        while queue and route is None:
            node = queue.pop(0)
            for nxt in sorted(edges.get(node, ())):
                if nxt in seen:
                    continue
                seen[nxt] = seen[node] + [nxt]
                if nxt in ends:
                    route = seen[nxt]
                    break
                queue.append(nxt)
        if route:
            plan.update({'can_fly': True, 'route': [NODES[n][0] for n in route], 'hops': len(route) - 1})
        else:
            plan['can_fly'], plan['reason'] = False, 'no connection through discovered flight points'
    return plan


def travel_evidence(route, profile, audience='party'):
    """The asker's own side of a route: level and territory warnings (public) and
    whether they can fly it with their own discovered flight points (``audience``:
    'party' in Party, 'private' in a whisper; never public)."""
    if not route or not profile:
        return []
    from chatter_instances import _SIDE
    from chatter_geography import NAMES
    facts = route.facts if hasattr(route, 'facts') else route
    out = []
    safety = {'asker_level': profile['level'], 'asker_faction': profile['faction'] or 'unknown'}
    levels = facts.get('levels')
    lo = None
    if isinstance(levels, dict):
        lo = levels.get('min')
    elif isinstance(levels, (list, tuple)) and levels:
        lo = levels[0]
    elif isinstance(levels, str):
        m = re.match(r'\s*(\d+)', levels)
        lo = int(m.group(1)) if m else None
    if lo and profile['level'] and profile['level'] < int(lo) - 2:
        safety['level_warning'] = f"{facts.get('to')} is {levels}; the asker is level {profile['level']}"
    enemy = {'Alliance': 'Horde', 'Horde': 'Alliance'}.get(profile['faction'], '')
    by_name = {v: k for k, v in NAMES.items()}
    zones = [facts.get('to')] + [s.get('to') for s in facts.get('steps') or [] if isinstance(s, dict)]
    hostile = [z for z in zones if z and enemy and _SIDE.get(by_name.get(z)) == enemy]
    if hostile:
        safety['hostile_territory'] = sorted(set(hostile))
    out.append(Evidence(kind='route_safety', source='server_data', status='found', facts=safety, audience='public',
                        note="the asker's own level and faction against the destination and the zones on the way"))
    if facts.get('from') in (None, '', 'unknown'):
        return out
    flights = flight_plan(profile, facts.get('from'), facts.get('to'))
    flights['rule'] = ('suggest flying only when can_fly is true, along this route; otherwise give the road '
                       'directions or say flying is not available to them yet')
    out.append(Evidence(kind='asker_flights', source='server_data', status='found', facts=flights,
                        audience='private' if audience == 'private' else 'party',
                        note="the asker's own discovered flight points and faction; bots' flight cheats do not apply"))
    return out


# -- delivered-line check -------------------------------------------------------------

_SELF_LEVEL = re.compile(r"\b(?:i'?m|i am|im)\s+(?:only |just |still |almost |nearly )?(?:level|lvl|lv)\s*(\d{1,2})\b|"
                         r"\bmy level(?: is|'s)?\s*(\d{1,2})\b|\b(?:level|lvl)\s*(\d{1,2}) here\b", re.I)
_ALT = re.compile(r"\bmy (?:(?:level|lvl) \d{1,2} |lowbie |little )?(?:alt|alts|main|other character|twink)\b|"
                  r"\bon my (?:alt|main)\b", re.I)


_PROF_STEM = {'blacksmith': 'Blacksmithing', 'leatherwork': 'Leatherworking', 'alchem': 'Alchemy', 'herbalis': 'Herbalism',
              'mining': 'Mining', 'miner': 'Mining', 'tailor': 'Tailoring', 'engineer': 'Engineering',
              'enchant': 'Enchanting', 'skinn': 'Skinning', 'jewelcraft': 'Jewelcrafting', 'scribe': 'Inscription',
              'inscription': 'Inscription'}
_PROF_CLAIM = re.compile(
    r"\b(?:i'?m (?:a |an )?|i am (?:a |an )?|i (?:have|got|do|know|use|level(?:ed)?) |my |just |only |still )"
    r"(blacksmith\w*|leatherwork\w*|alchem\w*|herbalis\w*|mining|miner|tailor\w*|engineer\w*|enchant\w*|"
    r"skinn\w*|jewelcraft\w*|scribe|inscription)\b", re.I)


def self_claim_reason(message, level, professions=None):
    """'self_alt' / 'self_level' / 'self_profession' when a bot line contradicts its
    own character, else ''. ``professions`` None means unknown (not checked)."""
    text = str(message or '')
    if _ALT.search(text):
        return 'self_alt'
    if level:
        for m in _SELF_LEVEL.finditer(text):
            said = int(next(g for g in m.groups() if g))
            if said != int(level):
                return 'self_level'
    if professions is not None:
        have = {str(p).casefold() for p in professions}
        for m in _PROF_CLAIM.finditer(text):
            word = m.group(1).casefold()
            name = next((v for k, v in _PROF_STEM.items() if word.startswith(k)), '')
            if name and name.casefold() not in have and not re.search(r"\b(?:no|not|don'?t|never)\b", text[:m.start()], re.I):
                return 'self_profession'       # "just blacksmithing" from a bot without it
    return ''
