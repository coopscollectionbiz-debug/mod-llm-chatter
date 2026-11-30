"""Static map geography for travel questions (no database, no model call).

Bots used to refuse every travel question because the realm data layer has no
route records, even though "Redridge is east of Elwynn" is the same for every
player and every realm. This module holds a small, hand-checked table of zone
borders and the public ways between continents (tram, boats, zeppelins, the
orb, the Dark Portal), and answers "how do I get to X" with a ``route``
evidence record found from the asker's zone.

What it deliberately does not claim:

- flight paths. Whether a flight is available depends on which flight points
  that character has discovered, so the record says flight was not checked and
  the factual guard keeps refusing "fly to ..." for these records;
- landmarks or roads the table does not list, and whether a zone is safe for
  the asker's faction or level (the destination's level range is given).

Direction convention: WoW world coordinates grow north on +x and west on +y.
Border directions are written by hand and were checked against the 3.3.5
client's WorldMapArea.dbc: every one is within 45 degrees of the bearing
between the two zones' map centres. The overall compass direction between
two distant zones comes from ``MAP_BOUNDS``, the same client map rectangles
(map, min x, max x, min y, max y), extracted once. The older
``ZONE_COORDINATES`` boxes are rough and wrong for several Outland and
Northrend pairs, so they are not used here.
"""

import heapq
import re

from chatter_constants import ZONE_LEVELS, ZONE_NAMES
from chatter_evidence import Evidence

NAMES = dict(ZONE_NAMES)
NAMES.update({36: 'Alterac Mountains'})

# A city sits inside a zone; leaving the city puts you in that zone.
CITY_PARENT = {
    1519: 12,    # Stormwind City -> Elwynn Forest
    1537: 1,     # Ironforge -> Dun Morogh
    1497: 85,    # Undercity -> Tirisfal Glades
    1637: 14,    # Orgrimmar -> Durotar
    1638: 215,   # Thunder Bluff -> Mulgore
    1657: 141,   # Darnassus -> Teldrassil
    3557: 3524,  # The Exodar -> Azuremyst Isle
    3487: 3430,  # Silvermoon City -> Eversong Woods
    3703: 3519,  # Shattrath City -> Terokkar Forest
    4395: 2817,  # Dalaran -> Crystalsong Forest
}

# (zone_a, zone_b, direction of b from a, landmark on the way from a to b or '').
BORDERS = [
    # Eastern Kingdoms
    (12, 40, 'west', ''),
    (12, 10, 'south', ''),
    (12, 44, 'east', 'the road east through Eastvale Logging Camp to Lakeshire'),
    (44, 10, 'southwest', 'Three Corners'),
    (44, 46, 'north', ''),
    (40, 10, 'east', ''),
    (10, 33, 'south', ''),
    (10, 41, 'east', ''),
    (41, 8, 'east', ''),
    (8, 4, 'south', ''),
    (46, 51, 'north', 'Blackrock Mountain'),
    (1, 38, 'east', ''),
    (38, 11, 'north', 'the Dun Algaz tunnel'),
    (38, 3, 'south', ''),
    (11, 45, 'north', 'Thandol Span'),
    (45, 267, 'west', ''),
    (267, 47, 'northeast', ''),
    (267, 130, 'northwest', ''),
    (267, 36, 'north', ''),
    (130, 85, 'north', ''),
    (85, 28, 'east', 'the Bulwark'),
    (28, 139, 'east', ''),
    (3430, 3433, 'south', ''),
    (3433, 139, 'south', 'the Thalassian Pass'),
    # Kalimdor
    (14, 17, 'west', ''),
    (17, 215, 'west', ''),
    (17, 331, 'north', ''),
    (17, 406, 'northwest', ''),
    (17, 15, 'southeast', ''),
    (17, 400, 'south', 'the Great Lift'),
    (331, 406, 'west', ''),
    (331, 148, 'northwest', ''),
    (331, 361, 'north', ''),
    (331, 16, 'east', ''),
    (361, 618, 'northeast', 'Timbermaw Hold'),
    (361, 493, 'north', 'Timbermaw Hold'),
    (406, 405, 'southwest', ''),
    (405, 357, 'south', ''),
    (357, 400, 'east', ''),
    (400, 440, 'southeast', ''),
    (440, 490, 'west', ''),
    (490, 1377, 'west', ''),
    (3524, 3525, 'north', ''),
    # Outland
    (3483, 3521, 'west', ''),
    (3483, 3519, 'southwest', ''),
    (3521, 3518, 'south', ''),
    (3521, 3519, 'southeast', ''),
    (3521, 3522, 'north', ''),
    (3519, 3520, 'east', ''),
    (3519, 3518, 'west', ''),
    # Northrend
    (3537, 65, 'east', ''),
    (3537, 3711, 'north', ''),
    (65, 394, 'east', ''),
    (65, 2817, 'north', ''),
    (394, 495, 'south', ''),
    (394, 66, 'north', ''),
]

# (means, zone_a, zone_b, description). Usable both ways. Towns named are where
# the ride leaves from; the record says which side's town it is.
TRANSPORTS = [
    ('tram', 1519, 1537, 'Deeprun Tram between Stormwind and Ironforge', 'Alliance'),
    ('boat', 11, 148, 'boat between Menethil Harbor and Auberdine', 'Alliance'),
    ('boat', 11, 15, 'boat between Menethil Harbor and Theramore', 'Alliance'),
    ('boat', 148, 141, "boat between Auberdine and Rut'theran Village", 'Alliance'),
    ('boat', 148, 3524, 'boat between Auberdine and Azuremyst Isle', 'Alliance'),
    ('boat', 1519, 3537, 'boat between Stormwind Harbor and Valiance Keep', 'Alliance'),
    ('boat', 11, 495, 'boat between Menethil Harbor and Valgarde', 'Alliance'),
    ('boat', 33, 17, 'boat between Booty Bay and Ratchet', 'neutral'),
    ('zeppelin', 14, 85, 'zeppelin between the towers outside Orgrimmar and outside Undercity', 'Horde'),
    ('zeppelin', 14, 33, "zeppelin between outside Orgrimmar and Grom'gol", 'Horde'),
    ('zeppelin', 85, 33, "zeppelin between outside Undercity and Grom'gol", 'Horde'),
    ('zeppelin', 14, 3537, 'zeppelin between outside Orgrimmar and Warsong Hold', 'Horde'),
    ('zeppelin', 85, 495, 'zeppelin between outside Undercity and Vengeance Landing', 'Horde'),
    ('orb', 1497, 3487, 'orb of translocation between Undercity and Silvermoon', 'Horde'),
    ('portal', 4, 3483, 'the Dark Portal in the Blasted Lands', 'neutral'),
]

# WorldMapArea.dbc (3.3.5 client) rectangles for the zones named above.
MAP_BOUNDS = {
    1: (0, -7160, -3877, -3123, 1802),  # Dun Morogh
    3: (0, -7548, -5890, -4567, -2079),  # Badlands
    4: (0, -12800, -10567, -4592, -1242),  # Blasted Lands
    8: (0, -11150, -9621, -4517, -2223),  # Swamp of Sorrows
    10: (0, -11517, -9717, -1867, 833),  # Duskwood
    11: (0, -4904, -2148, -4525, -390),  # Wetlands
    12: (0, -10254, -7940, -1935, 1535),  # Elwynn Forest
    14: (1, -1717, 1808, -7250, -1962),  # Durotar
    15: (1, -5533, -2033, -6225, -975),  # Dustwallow Marsh
    16: (1, 1960, 5342, -8348, -3277),  # Azshara
    17: (1, -5144, 1612, -7510, 2623),  # The Barrens
    28: (0, 500, 3367, -3883, 417),  # Western Plaguelands
    33: (0, -15423, -11169, -4160, 2221),  # Stranglethorn Vale
    36: (0, -367, 1500, -2017, 783),  # Alterac Mountains
    38: (0, -6327, -4488, -4752, -1994),  # Loch Modan
    40: (0, -11733, -9400, -483, 3017),  # Westfall
    41: (0, -11533, -9867, -3333, -833),  # Deadwind Pass
    44: (0, -10023, -8575, -3742, -1571),  # Redridge Mountains
    45: (0, -2533, -133, -4467, -867),  # Arathi Highlands
    46: (0, -8983, -7031, -3196, -267),  # Burning Steppes
    47: (0, -1100, 1467, -5425, -1575),  # The Hinterlands
    51: (0, -7587, -6100, -2554, -323),  # Searing Gorge
    65: (571, 1835, 5575, -1981, 3627),  # Dragonblight
    66: (571, 4340, 7669, -5594, -600),  # Zul'Drak
    67: (571, 5456, 10198, -5271, 1842),  # The Storm Peaks
    85: (0, 825, 3837, -1485, 3033),  # Tirisfal Glades
    130: (0, -1133, 1667, -750, 3450),  # Silverpine Forest
    139: (0, 1017, 3704, -6319, -2288),  # Eastern Plaguelands
    141: (1, 8438, 11831, -1277, 3815),  # Teldrassil
    148: (1, 3967, 8333, -3608, 2942),  # Darkshore
    210: (571, 5246, 9427, -827, 5444),  # Icecrown
    215: (1, -3698, -273, -3090, 2048),  # Mulgore
    267: (0, -1733, 400, -2133, 1067),  # Hillsbrad Foothills
    331: (1, 829, 4673, -4067, 1700),  # Ashenvale
    357: (1, -7000, -2367, -1508, 5442),  # Feralas
    361: (1, 3300, 7133, -4108, 1642),  # Felwood
    394: (571, 2017, 5517, -6360, -1110),  # Grizzly Hills
    400: (1, -6900, -3967, -4833, -433),  # Thousand Needles
    405: (1, -2546, 452, -262, 4233),  # Desolace
    406: (1, -340, 2917, -1637, 3246),  # Stonetalon Mountains
    440: (1, -10475, -5875, -7119, -219),  # Tanaris
    490: (1, -8433, -5967, -3167, 533),  # Un'Goro Crater
    493: (1, 6952, 8492, -3690, -1381),  # Moonglade
    495: (571, -915, 3117, -7444, -1398),  # Howling Fjord
    618: (1, 3800, 8533, -7417, -317),  # Winterspring
    1377: (1, -8281, -5958, -946, 2538),  # Silithus
    1497: (0, 1238, 1878, -86, 873),  # Undercity
    1519: (0, -9154, -7996, -15, 1723),  # Stormwind City
    1537: (0, -5097, -4569, -1504, -714),  # Ironforge
    1637: (1, 1338, 2274, -5083, -3681),  # Orgrimmar
    1638: (1, -1546, -850, -527, 517),  # Thunder Bluff
    1657: (1, 9533, 10238, 1880, 2938),  # Darnassus
    2817: (571, 4688, 6502, -1279, 1444),  # Crystalsong Forest
    3430: (530, 7758, 11042, -9412, -4488),  # Eversong Woods
    3433: (530, 6067, 8267, -8583, -5283),  # Ghostlands
    3483: (530, -1962, 1481, 375, 5540),  # Hellfire Peninsula
    3487: (530, 9347, 10154, -7612, -6401),  # Silvermoon City
    3518: (530, -3642, 42, 4771, 10296),  # Nagrand
    3519: (530, -4600, -1000, 1683, 7083),  # Terokkar Forest
    3520: (530, -5615, -1948, -1275, 4225),  # Shadowmoon Valley
    3521: (530, -1417, 1935, 4448, 9475),  # Zangarmarsh
    3522: (530, 792, 4408, 3421, 8846),  # Blade's Edge Mountains
    3523: (530, 1740, 5456, -92, 5483),  # Netherstorm
    3524: (530, -5508, -2794, -14571, -10500),  # Azuremyst Isle
    3525: (530, -2933, -758, -13337, -10075),  # Bloodmyst Isle
    3537: (571, 1054, 4898, 2806, 8571),  # Borean Tundra
    3557: (530, -4314, -3610, -12123, -11066),  # The Exodar
    3703: (530, -2345, -1474, 4829, 6135),  # Shattrath City
    3711: (571, 4383, 7287, 2573, 6929),  # Sholazar Basin
    4080: (530, 11350, 13569, -8629, -5302),  # Isle of Quel'Danas
    4197: (571, 3733, 5717, 1354, 4329),  # Wintergrasp
    4228: (578, 223, 1956, -262, 2338),  # The Oculus
    4395: (571, 0, 0, 0, 0),  # Dalaran
}

OPPOSITE = {'north': 'south', 'south': 'north', 'east': 'west', 'west': 'east', 'northeast': 'southwest',
            'southwest': 'northeast', 'northwest': 'southeast', 'southeast': 'northwest'}
MAX_STEPS = 10

# Names and short forms players type. Longest first so "stormwind city" wins over "stormwind".
_ALIASES = {
    'sw': 1519, 'stormwind': 1519, 'if': 1537, 'org': 1637, 'orgrimmar': 1637, 'uc': 1497, 'tb': 1638,
    'darn': 1657, 'exodar': 3557, 'silvermoon': 3487, 'shatt': 3703, 'shattrath': 3703, 'dal': 4395,
    'elwynn': 12, 'redridge': 44, 'rr': 44, 'stranglethorn': 33, 'stv': 33, 'silverpine': 130, 'hillsbrad': 267,
    'arathi': 45, 'stonetalon': 406, 'dustwallow': 15, "un'goro": 490, 'ungoro': 490, 'hinterlands': 47,
    'searing': 51, 'burning steppes': 46, 'steppes': 46, 'deadwind': 41, 'swamp of sorrows': 8, 'blasted lands': 4,
    'wpl': 28, 'epl': 139, 'tirisfal': 85, 'eversong': 3430, 'ghostlands': 3433, 'azuremyst': 3524,
    'bloodmyst': 3525, 'thousand needles': 400, 'needles': 400, 'barrens': 17, 'alterac': 36, 'hellfire': 3483,
    'zangarmarsh': 3521, 'zangar': 3521, 'terokkar': 3519, 'nagrand': 3518, 'shadowmoon': 3520,
    "blade's edge": 3522, 'blades edge': 3522, 'borean': 3537, 'howling fjord': 495, 'dragonblight': 65,
    'grizzly hills': 394, 'sholazar': 3711, "zul'drak": 66, 'crystalsong': 2817,
    # Towns that stand for their zone in a travel question.
    'lakeshire': 44, 'goldshire': 12, 'darkshire': 10, 'sentinel hill': 40, 'booty bay': 33, 'menethil': 11,
    'auberdine': 148, 'ratchet': 17, 'theramore': 15, 'southshore': 267, 'thelsamar': 38, 'astranaar': 331,
    'kharanos': 1, 'crossroads': 17, 'brill': 85,
}
TOWNS = {'lakeshire': 'Lakeshire', 'goldshire': 'Goldshire', 'darkshire': 'Darkshire', 'sentinel hill': 'Sentinel Hill',
         'booty bay': 'Booty Bay', 'menethil': 'Menethil Harbor', 'auberdine': 'Auberdine', 'ratchet': 'Ratchet',
         'theramore': 'Theramore', 'southshore': 'Southshore', 'thelsamar': 'Thelsamar', 'astranaar': 'Astranaar',
         'kharanos': 'Kharanos', 'crossroads': 'the Crossroads', 'brill': 'Brill'}
# Names that are ordinary words or too ambiguous to read as a place in free text.
_SKIP_NAMES = {'if', 'tb', 'rr', 'dal'}
_NAME_TO_ZONE = {name.casefold(): zid for zid, name in NAMES.items()}
_NAME_TO_ZONE.update({k: v for k, v in _ALIASES.items() if k not in _SKIP_NAMES})
_ZONE_RE = re.compile(r"(?<![\w'])(" + '|'.join(re.escape(n) for n in sorted(_NAME_TO_ZONE, key=len, reverse=True))
                      + r")(?![\w'])", re.I)
_FROM = re.compile(r"\bfrom\s+(?:the\s+)?$", re.I)
# "get exalted with", "get rep with", "get revered": a standing, not a place.
_NOT_TRAVEL = re.compile(r"\bget (?:to )?(?:exalted|revered|honou?red|friendly|neutral|rep|reputation|attuned|keyed)\b|"
                         r"\b(?:rep|reputation|standing) with\b", re.I)

QUESTION = re.compile(
    r"\b(?:how (?:do|can|would|should|to) (?:i |we |you |u )?(?:get|go|travel|reach|head|make it)|"
    r"(?:best|fastest|quickest|easiest) way (?:to|from|into)|way to (?:get|go) to|route (?:to|from)|"
    r"which way (?:to|is)|how far (?:to|is)|directions? to|path to|road to|"
    r"where(?:'s| is| are)\b|what(?:'s| is) (?:north|south|east|west) of|"
    r"(?:is|are) [a-z' ]{3,30} (?:north|south|east|west|next to|near|past|by)\b)", re.I)


def mentions(text):
    """Zones named in ``text`` as [(zone_id, after_from, name used)], in order of appearance."""
    out = []
    text = str(text or '')
    for m in _ZONE_RE.finditer(text):
        name = m.group(1).casefold()
        out.append((_NAME_TO_ZONE[name], bool(_FROM.search(text[:m.start()])), name))
    return out


def question(text):
    """(origin_zone or 0, destination_zone, name the player used) for a travel question, or None."""
    text = str(text or '')
    if not QUESTION.search(text):
        return None
    if _NOT_TRAVEL.search(text):
        return None       # "how do i get exalted with stormwind": reputation, not a route
    named = mentions(text)
    origins = [z for z, after_from, _ in named if after_from]
    targets = [(z, name) for z, after_from, name in named if not after_from]
    if not targets:
        return None
    return (origins[0] if origins else 0), targets[0][0], targets[0][1]


def _graph():
    graph = {}

    def add(a, b, step):
        graph.setdefault(a, []).append((b, step))
    for a, b, direction, via in BORDERS:
        add(a, b, {'to': NAMES[b], 'direction': direction, 'via': via, 'means': 'road', 'cost': 1.0})
        add(b, a, {'to': NAMES[a], 'direction': OPPOSITE[direction], 'via': '', 'means': 'road', 'cost': 1.0})
    for means, a, b, desc, side in TRANSPORTS:
        cost = 1.0 if means == 'tram' else 2.0
        add(a, b, {'to': NAMES[b], 'means': means, 'via': desc, 'side': side, 'cost': cost})
        add(b, a, {'to': NAMES[a], 'means': means, 'via': desc, 'side': side, 'cost': cost})
    for city, parent in CITY_PARENT.items():
        add(city, parent, {'to': NAMES[parent], 'means': 'road', 'via': f'leave {NAMES[city]}', 'cost': 0.2})
        add(parent, city, {'to': NAMES[city], 'means': 'road', 'via': f'on into {NAMES[city]}',
                           'cost': 0.2})
    return graph


GRAPH = _graph()


def path(origin, destination):
    """Cheapest list of steps from ``origin`` to ``destination`` (zone ids), or None."""
    if origin not in GRAPH or destination not in GRAPH:
        return None
    best = {origin: 0.0}
    queue = [(0.0, 0, origin, [])]
    tie = 0
    while queue:
        cost, _, zone, steps = heapq.heappop(queue)
        if zone == destination:
            return steps
        if len(steps) >= MAX_STEPS or cost > best.get(zone, 1e9):
            continue
        for nxt, step in GRAPH[zone]:
            total = cost + step['cost']
            if total < best.get(nxt, 1e9):
                best[nxt] = total
                tie += 1
                heapq.heappush(queue, (total, tie, nxt, steps + [step]))
    return None


def _centroid(zone):
    zone = CITY_PARENT.get(zone, zone)
    box = MAP_BOUNDS.get(zone)
    if not box:
        return None
    zmap, x0, x1, y0, y1 = box
    return zmap, (x0 + x1) / 2, (y0 + y1) / 2


def compass(origin, destination):
    """8-point direction of ``destination`` from ``origin`` on the same continent, or ''."""
    a, b = _centroid(origin), _centroid(destination)
    if not a or not b or a[0] != b[0]:
        return ''
    north, west = b[1] - a[1], b[2] - a[2]
    if abs(north) < 400 and abs(west) < 400:
        return ''
    ns = 'north' if north > 0 else 'south'
    ew = 'west' if west > 0 else 'east'
    if abs(north) > 2.4 * abs(west):
        return ns
    if abs(west) > 2.4 * abs(north):
        return ew
    return ns + ew


def _levels(zone):
    rng = ZONE_LEVELS.get(CITY_PARENT.get(zone, zone))
    return f'{rng[0]}-{rng[1]}' if rng else ''


def _neighbours(zone):
    out = []
    for nxt, step in GRAPH.get(zone, []):
        if step['means'] == 'road' and step.get('direction'):
            out.append(f"{step['to']} ({step['direction']})")
    return out


NOTE = ('same map for every player: give only these zones, directions and landmarks. '
        'Flight points not checked: never suggest flying.')


def route_evidence(origin, destination, asked=''):
    """One ``route`` record for a travel question. ``origin`` 0 means unknown.

    ``asked`` is the name the player used; a town ("lakeshire") is kept so the
    reply may name it, with the zone it stands for.
    """
    dest = NAMES.get(destination, '')
    if not dest:
        return []
    facts = {'to': dest, 'flight': 'not checked'}
    if asked and asked in TOWNS:
        facts['town'] = TOWNS[asked]
    levels = _levels(destination)
    if levels:
        facts['levels'] = levels
    if not origin or origin not in GRAPH:
        facts['from'] = 'unknown'
        facts['borders'] = _neighbours(CITY_PARENT.get(destination, destination))[:5]
        return [Evidence(kind='route', source='server_data', status='partial', facts=facts,
                         note=NOTE + ' Starting point unknown: ask where they are.')]
    facts['from'] = NAMES[origin]
    if origin == destination or CITY_PARENT.get(origin) == destination:
        facts['steps'] = []
        facts['already_there'] = True
        return [Evidence(kind='route', source='server_data', status='found', facts=facts, note=NOTE)]
    steps = path(origin, destination)
    if steps is None:
        facts['steps'] = 'no route in the map table'
        return [Evidence(kind='route', source='server_data', status='not_found', facts=facts, note=NOTE)]
    direction = compass(origin, destination)
    if direction:
        facts['direction'] = direction
    # Road steps drop 'means' (the top-level list has it) to keep long routes in the DATA budget.
    facts['steps'] = [{k: v for k, v in s.items() if k != 'cost' and v and not (k == 'means' and v == 'road')}
                      for s in steps]
    facts['means'] = sorted({s['means'] for s in steps})
    if len(steps) > 7:
        # A long trek: keep how it starts and ends so the record fits the DATA budget.
        facts['steps'] = facts['steps'][:3] + [{'skipped_steps': len(steps) - 6}] + facts['steps'][-3:]
    return [Evidence(kind='route', source='server_data', status='found', facts=facts, note=NOTE)]


def directions_in(record):
    """Compass words a route record supports."""
    words = set()
    steps = record.get('steps') if isinstance(record.get('steps'), list) else []
    values = [record.get('direction', '')] + [s.get('direction', '') for s in steps if isinstance(s, dict)]
    # A border "Elwynn Forest (west)" supports both "Elwynn is west" and
    # "Redridge is east of Elwynn", so borders allow the opposite word too.
    for border in record.get('borders') or []:
        found = re.search(r'\((\w+)\)', str(border))
        if found:
            values += [found.group(1), OPPOSITE.get(found.group(1), '')]
    for value in values:
        value = str(value)
        words.update(re.findall(r'(?:north|south)(?:east|west)', value))
        words.update(re.findall(r'(north|south|east|west)(?:east|west)?', value))
    return words
