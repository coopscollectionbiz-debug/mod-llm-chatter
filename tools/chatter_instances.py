"""Dungeon levels, zone level guidance and boss loot lists (Chatter 2.0 knowledge).

Kept apart, because players mix them up and each means something different:

- entry level: ``dungeon_access_template.min_level``, the server's own gate
  for zoning in (Deadmines 10). Read from the world DB at answer time.
- Dungeon Finder range: LFGDungeons.dbc MinLevel-MaxLevel and target levels
  (Deadmines 15-25, aimed at 19), the client's recommendation, frozen in
  ``chatter_dungeon_data`` from the realm's own DBC. Individual Progression
  rows in ``lfgdungeons_dbc`` (for example vanilla Onyxia at 60) are read live
  and reported next to the stock range, never silently replacing it.
- zone levels: ``chatter_constants.ZONE_LEVELS``, a module guidance table. It is
  not realm data (no client or world table carries zone level ranges in
  3.3.5), so the record says so.
- personal eligibility (this character's level, attunements, progression
  tier) is never decided here.

Boss loot lists come from the boss's own loot table (difficulty variant,
direct rows plus one level of reference tables), quality uncommon or better,
without chances and without encounter chests or quest-only rows.
"""

import re

from chatter_evidence import Evidence

# Player shorthand for dungeon names (classic and common TBC/WotLK). Values are
# LFGDungeons names; a name may map to several difficulty rows.
DUNGEON_ALIASES = {
    'rfc': 'Ragefire Chasm', 'ragefire': 'Ragefire Chasm', 'wc': 'Wailing Caverns', 'wailing caverns': 'Wailing Caverns',
    'dm': 'Deadmines', 'deadmines': 'Deadmines', 'the deadmines': 'Deadmines',
    'sfk': 'Shadowfang Keep', 'shadowfang': 'Shadowfang Keep', 'shadowfang keep': 'Shadowfang Keep',
    'bfd': 'Blackfathom Deeps', 'blackfathom': 'Blackfathom Deeps', 'stocks': 'Stormwind Stockade',
    'stockade': 'Stormwind Stockade', 'gnomer': 'Gnomeregan', 'gnomeregan': 'Gnomeregan',
    'rfk': 'Razorfen Kraul', 'razorfen kraul': 'Razorfen Kraul', 'rfd': 'Razorfen Downs', 'razorfen downs': 'Razorfen Downs',
    'ulda': 'Uldaman', 'uldaman': 'Uldaman', 'zf': "Zul'Farrak", "zul'farrak": "Zul'Farrak", 'zulfarrak': "Zul'Farrak",
    'mara': 'Maraudon', 'maraudon': 'Maraudon', 'st': 'Sunken Temple', 'sunken temple': 'Sunken Temple',
    'brd': 'Blackrock Depths', 'blackrock depths': 'Blackrock Depths', 'lbrs': 'Lower Blackrock Spire',
    'ubrs': 'Upper Blackrock Spire', 'dire maul': 'Dire Maul', 'strat': 'Stratholme', 'stratholme': 'Stratholme',
    'scholo': 'Scholomance', 'scholomance': 'Scholomance', 'scarlet monastery': 'Scarlet Monastery',
    'ramps': 'Hellfire Ramparts', 'onyxia': "Onyxia's Lair", 'ony': "Onyxia's Lair", 'naxx': 'Naxxramas',
    'naxxramas': 'Naxxramas', 'mc': 'Molten Core', 'molten core': 'Molten Core', 'bwl': 'Blackwing Lair',
    'kara': 'Karazhan', 'karazhan': 'Karazhan', 'uk': 'Utgarde Keep', 'utgarde keep': 'Utgarde Keep',
    'nexus': 'The Nexus', 'an': 'Azjol-Nerub', 'azjol-nerub': 'Azjol-Nerub',
}
_DUNGEON_RE = re.compile(r"(?<![\w'])(" + '|'.join(re.escape(a) for a in sorted(DUNGEON_ALIASES, key=len, reverse=True))
                         + r")(?![\w'])", re.I)
_LEVEL_Q = re.compile(r"\b(?:what|which) (?:lvl|level)\b|\bhow high\b|\blevel (?:range|req|requirement)\b|"
                      r"\b(?:ok|okay|fine) at (?:lvl |level )?\d+|\btoo low\b|\bmin(?:imum)? (?:lvl|level)\b|"
                      r"\bat \d+ ok\b|\b\d+ (?:ok|okay)\b|\bwhat (?:lvl|level) (?:is|for)\b|\bwhat level do i need\b", re.I)
_LEVEL_AT = re.compile(r"\bwhere (?:should|can|do) (?:i|we) (?:level|quest|go)\b[^?.!]{0,20}?\b(?:at|lvl|level)\s*(\d{1,2})\b|"
                       r"\b(?:level|lvl|quest)ing (?:zone|spot)s? (?:for|at) (\d{1,2})\b", re.I)
_ZONE_LEVEL_Q = re.compile(r"\bwhat (?:lvl|level)(?: range)? (?:is|are)\b|\bwhat (?:lvl|level) for\b", re.I)
# "where should i level?" with no number: the asker's own level is used.
_LEVEL_WHERE = re.compile(r"\bwhere (?:should|can|do) (?:i|we) (?:level|quest)(?:ing)?\b|"
                          r"\b(?:good|best|decent) (?:place|spot|zone|area)s? (?:to (?:level|quest)|for (?:leveling|questing))\b|"
                          r"\b(?:leveling|questing) (?:zone|spot|place|area)s?\b", re.I)
_LEVEL_NUM = re.compile(r"\b(?:at|around|for|lvl|level|about|near)\s*(\d{1,2})\b|\b(\d{1,2})\s*(?:ish|\+)?\s*\??$")
_DUNGEON_WHERE = re.compile(r"\bwhere(?:'s| is| are|s)?\b|\blocated\b|\bentrance\b|\bhow do (?:i|we|you) get (?:to|into)\b|"
                            r"\bis (?:it |that )?in\b|\bin (?:the )?[a-z' ]{3,30}(?:,)? right\b|\bwhich zone\b", re.I)

# Where each instance's entrance is (instance map -> zone id, landmark). Common
# knowledge for 3.3.5, checked against the continent of the realm's own
# entrance portals (chatter_taxi_data.ENTRANCE_CONTINENTS, AreaTrigger.dbc +
# areatrigger_teleport) by tests/test_more_knowledge.py.
ENTRANCES = {
    33: (130, 'Shadowfang Keep, south of the Sepulcher'), 34: (1519, 'the Stockade, in the Mage Quarter canals'),
    36: (40, 'Moonbrook, in southern Westfall'), 43: (17, 'the Lushwater Oasis caves, west of the Crossroads'),
    47: (17, 'the southern Barrens, near Thousand Needles'), 48: (331, "Zoram Strand, on Ashenvale's coast"),
    70: (3, 'the north of the Badlands'), 90: (1, 'west Dun Morogh, by the Gnomeregan gates'),
    109: (8, 'the Pool of Tears in the Swamp of Sorrows'), 129: (17, 'the southern Barrens, near Thousand Needles'),
    189: (85, 'the Scarlet Monastery, in northeast Tirisfal Glades'), 209: (440, 'northwest Tanaris'),
    229: (46, 'Blackrock Mountain, between Searing Gorge and Burning Steppes'),
    230: (46, 'Blackrock Mountain, between Searing Gorge and Burning Steppes'),
    249: (15, 'Wyrmbog, in southern Dustwallow Marsh'), 269: (440, 'the Caverns of Time, in eastern Tanaris'),
    289: (28, "Caer Darrow, in Western Plaguelands"), 309: (33, 'northeast Stranglethorn Vale'),
    329: (139, 'northern Eastern Plaguelands'), 349: (405, 'southwest Desolace'),
    389: (1637, 'the Cleft of Shadow in Orgrimmar'), 409: (46, 'Blackrock Mountain, between Searing Gorge and Burning Steppes'),
    429: (357, 'central Feralas'), 469: (46, 'Blackrock Mountain, between Searing Gorge and Burning Steppes'),
    509: (1377, "the Gates of Ahn'Qiraj, in southern Silithus"), 531: (1377, "the Gates of Ahn'Qiraj, in southern Silithus"),
    532: (41, 'Karazhan, in Deadwind Pass'), 533: (65, 'above Wintergarde Keep, Dragonblight'),
    534: (440, 'the Caverns of Time, in eastern Tanaris'), 540: (3483, 'Hellfire Citadel, Hellfire Peninsula'),
    542: (3483, 'Hellfire Citadel, Hellfire Peninsula'), 543: (3483, 'Hellfire Citadel, Hellfire Peninsula'),
    544: (3483, 'Hellfire Citadel, Hellfire Peninsula'), 545: (3521, 'Coilfang Reservoir, Zangarmarsh'),
    546: (3521, 'Coilfang Reservoir, Zangarmarsh'), 547: (3521, 'Coilfang Reservoir, Zangarmarsh'),
    548: (3521, 'Coilfang Reservoir, Zangarmarsh'), 550: (3523, 'Tempest Keep, Netherstorm'),
    552: (3523, 'Tempest Keep, Netherstorm'), 553: (3523, 'Tempest Keep, Netherstorm'),
    554: (3523, 'Tempest Keep, Netherstorm'), 555: (3519, 'Auchindoun, southern Terokkar Forest'),
    556: (3519, 'Auchindoun, southern Terokkar Forest'), 557: (3519, 'Auchindoun, southern Terokkar Forest'),
    558: (3519, 'Auchindoun, southern Terokkar Forest'), 560: (440, 'the Caverns of Time, in eastern Tanaris'),
    564: (3520, 'the Black Temple, eastern Shadowmoon Valley'), 565: (3522, "Gruul's Lair, Blade's Edge Mountains"),
    568: (3433, "Zul'Aman, eastern Ghostlands"), 574: (495, 'Utgarde Keep, Howling Fjord'),
    575: (495, 'Utgarde Keep, Howling Fjord'), 576: (3537, 'Coldarra, in western Borean Tundra'),
    578: (3537, 'Coldarra, in western Borean Tundra'), 580: (4080, "the Sunwell, Isle of Quel'Danas"),
    585: (4080, "Isle of Quel'Danas"), 595: (440, 'the Caverns of Time, in eastern Tanaris'),
    599: (67, 'Ulduar, in the Storm Peaks'), 600: (394, "Drak'Tharon Keep, on the Grizzly Hills and Zul'Drak border"),
    601: (65, 'Azjol-Nerub, in Dragonblight'), 602: (67, 'Ulduar, in the Storm Peaks'),
    603: (67, 'Ulduar, in the Storm Peaks'), 604: (66, "Gundrak, in northeast Zul'Drak"),
    608: (4395, 'the Violet Citadel, in Dalaran'), 615: (65, 'the Wyrmrest Temple, Dragonblight'),
    616: (3537, 'Coldarra, in western Borean Tundra'), 619: (65, 'Azjol-Nerub, in Dragonblight'),
    624: (4197, 'Wintergrasp Fortress'), 631: (210, 'Icecrown Citadel'), 632: (210, 'Icecrown Citadel'),
    649: (210, 'the Argent Tournament, northeast Icecrown'), 650: (210, 'the Argent Tournament, northeast Icecrown'),
    658: (210, 'Icecrown Citadel'), 668: (210, 'Icecrown Citadel'), 724: (65, 'the Wyrmrest Temple, Dragonblight'),
}

# Home side of the leveling zones (contested zones are left unmarked).
_SIDE = {1: 'Alliance', 12: 'Alliance', 141: 'Alliance', 3524: 'Alliance', 38: 'Alliance', 40: 'Alliance',
         148: 'Alliance', 3525: 'Alliance', 44: 'Alliance', 10: 'Alliance', 11: 'Alliance',
         1519: 'Alliance', 1537: 'Alliance', 1657: 'Alliance', 3557: 'Alliance',
         14: 'Horde', 85: 'Horde', 215: 'Horde', 3430: 'Horde', 17: 'Horde', 130: 'Horde', 3433: 'Horde',
         1637: 'Horde', 1638: 'Horde', 1497: 'Horde', 3487: 'Horde'}


def dungeon_named(text):
    """The LFGDungeons name a line refers to, or ''."""
    m = _DUNGEON_RE.search(str(text or ''))
    return DUNGEON_ALIASES[m.group(1).casefold()] if m else ''


def detect(text):
    """('dungeon', name) / ('zone_levels', {...}) / None for a level question."""
    text = str(text or '')
    name = dungeon_named(text)
    if name and _LEVEL_Q.search(text):
        return 'dungeon', name
    if name and _DUNGEON_WHERE.search(text):
        return 'dungeon_location', name
    at = _LEVEL_AT.search(text)
    if at:
        return 'zone_levels', {'level': int(at.group(1) or at.group(2))}
    if _LEVEL_WHERE.search(text):
        number = _LEVEL_NUM.search(text)
        level = int(number.group(1) or number.group(2)) if number else 0
        if not number or 1 <= level <= 80:
            # No number: the asker's own level fills it in (chatter_profile).
            return 'zone_levels', {'level': level} if level else {'level': 0, 'own_level': True}
    if _ZONE_LEVEL_Q.search(text) or _LEVEL_Q.search(text):
        from chatter_geography import mentions
        zones = [z for z, _, _ in mentions(text)]
        if zones:
            return 'zone_levels', {'zone': zones[0]}
    return None


def _server(kind, status, facts, note=''):
    return Evidence(kind=kind, source='server_data', status=status, facts=facts, audience='public', note=note)


def lookup_dungeon(reader, name, deadline):
    from chatter_dungeon_data import DUNGEONS
    rows = [(i, d) for i, d in DUNGEONS.items() if d[0] == name]
    if not rows:
        return [_server('dungeon', 'not_found', {'name': name})]
    map_id = rows[0][1][1]
    normal = next((d for _, d in rows if d[2] == 0), rows[0][1])
    facts = {'name': name, 'type': normal[8], 'finder_min': normal[3], 'finder_max': normal[4],
             'finder_target': normal[5], 'target_min': normal[6], 'target_max': normal[7]}
    access = reader.query('SELECT difficulty, min_level, max_level FROM dungeon_access_template WHERE map_id = %s '
                          'ORDER BY difficulty LIMIT 4', (int(map_id),), deadline)
    for row in access:
        if int(row['difficulty']) == 0 and int(row['min_level'] or 0):
            facts['entry_level'] = int(row['min_level'])
        elif int(row['difficulty']) == 1 and int(row['min_level'] or 0):
            facts['heroic_entry_level'] = int(row['min_level'])
    overrides = reader.query('SELECT Name_Lang_enUS AS name, MinLevel, MaxLevel, Target_Level FROM lfgdungeons_dbc '
                             'WHERE MapID = %s LIMIT 3', (int(map_id),), deadline)
    if overrides:
        o = overrides[0]
        facts['progression_variant'] = {'name': o['name'], 'finder_min': int(o['MinLevel']),
                                        'finder_max': int(o['MaxLevel']), 'finder_target': int(o['Target_Level'])}
    facts['personal_eligibility'] = 'not checked (level, attunement and progression)'
    note = ('entry_level is the server gate for zoning in; finder range is the Dungeon Finder recommendation; '
            'AutoBalance can rescale the instance')
    return [_server('dungeon', 'found', facts, note)]


def lookup_dungeon_location(name):
    """Where a dungeon's entrance is (static table) plus its Dungeon Finder range."""
    from chatter_dungeon_data import DUNGEONS
    from chatter_geography import NAMES
    rows = [d for d in DUNGEONS.values() if d[0] == name]
    if not rows or rows[0][1] not in ENTRANCES:
        return [_server('dungeon_location', 'not_found', {'name': name})]
    normal = next((d for d in rows if d[2] == 0), rows[0])
    zone, place = ENTRANCES[normal[1]]
    facts = {'name': name, 'zone': NAMES.get(zone, ''), 'entrance': place,
             'finder_min': normal[3], 'finder_max': normal[4], 'target_min': normal[6], 'target_max': normal[7]}
    return [_server('dungeon_location', 'found', facts,
                    'entrance from a static map table; level range is the Dungeon Finder recommendation')]


def lookup_zone_levels(extra, profile=None):
    from chatter_constants import ZONE_LEVELS
    from chatter_geography import NAMES
    note = 'rough guidance from the module zone table, not realm data; check the quest log for real quest levels'
    if extra.get('zone'):
        zone = int(extra['zone'])
        rng = ZONE_LEVELS.get(zone)
        if not rng:
            return [_server('zone_levels', 'not_found', {'zone': NAMES.get(zone, '')}, note)]
        z = {'zone': NAMES.get(zone, ''), 'min': rng[0], 'max': rng[1]}
        if zone in _SIDE:
            z['side'] = _SIDE[zone]
        return [_server('zone_levels', 'found', {'zones': [z], 'guidance': True}, note)]
    level = int(extra.get('level') or 0)
    faction = (profile or {}).get('faction', '')
    facts = {'guidance': True}
    if not level and profile and profile.get('level'):
        level = int(profile['level'])
        facts['level_source'] = "the asker's own level"
    if not level:
        facts.update({'level': 'unknown', 'zones': []})
        return [_server('zone_levels', 'partial', facts, note + '; ask what level they are')]
    enemy = {'Alliance': 'Horde', 'Horde': 'Alliance'}.get(faction, '')
    zones = [{'zone': NAMES[z], 'min': lo, 'max': hi, **({'side': _SIDE[z]} if z in _SIDE else {})}
             for z, (lo, hi) in sorted(ZONE_LEVELS.items(), key=lambda kv: kv[1])
             if lo <= level <= hi and z in NAMES and (z < 3000 if level < 58 else z >= 3000 or z in _NORTHREND)
             and _SIDE.get(z) != enemy]
    facts.update({'level': level, 'zones': zones[:8]})
    facts['faction'] = faction or 'asker faction unknown'
    return [_server('zone_levels', 'found' if zones else 'not_found', facts, note)]


_NORTHREND = {3537, 495, 65, 394, 66, 3711, 2817, 67, 210, 4197}


_TITLES = {'mr', 'mr.', 'lord', 'lady', 'captain', 'king', 'queen', 'prince', 'princess', 'baron', 'general', 'high',
           'the', 'of', 'overlord', 'chief', 'archmage', 'warlord', 'grand', 'magister'}


def boss_aliases(name):
    """Words a player uses for a boss: the full name, a distinctive last word, CamelCase initials ("vc")."""
    base = name.split(',')[0].strip()
    words = [w for w in re.findall(r"[A-Za-z']+", base)]
    out = {base.casefold()}
    distinct = [w for w in words if w.casefold() not in _TITLES]
    if distinct:
        out.add(distinct[-1].casefold())
        caps = re.findall(r'[A-Z]', distinct[-1])
        if len(caps) >= 2:
            out.add(''.join(caps).casefold())
    return out


def lookup_boss_loot(reader, intent, world, deadline, resolve_boss, bosses):
    boss, status = resolve_boss(reader, world, intent.extra.get('boss_text', ''), deadline)
    if not boss:
        listed = bosses(reader, world, deadline)
        for e in listed:
            e.note = (e.note + '; ' if e.note else '') + 'which boss was not clear: ask, do not guess'
        return listed
    difficulty = int(world.get('difficulty') or 0)
    entry = int(boss.get(f'difficulty_entry_{difficulty}') or 0) if difficulty else 0
    entry = entry or int(boss['entry'])
    lootid = reader.query('SELECT lootid FROM creature_template WHERE entry = %s', (entry,), deadline)
    lootid = int(lootid[0]['lootid'] or 0) if lootid else 0
    facts = {'boss': boss['name'], 'difficulty': difficulty}
    if not lootid:
        facts['direct_drops'] = []
        return [_server('loot', 'partial', facts, 'no loot table configured for this boss; a chest may hold it')]
    rows = reader.query(
        'SELECT l.Item, l.Reference, l.QuestRequired, it.name, it.Quality FROM creature_loot_template l '
        'LEFT JOIN item_template it ON it.entry = l.Item WHERE l.Entry = %s LIMIT 60', (lootid,), deadline)
    direct = [r['name'] for r in rows if not int(r['Reference'] or 0) and not int(r['QuestRequired'] or 0)
              and r['name'] and int(r['Quality'] or 0) >= 2]
    refs = sorted({int(r['Reference']) for r in rows if int(r['Reference'] or 0)})
    shared, truncated = [], len(rows) >= 60
    if refs:
        ref_rows = reader.query(
            f'SELECT it.name, it.Quality, r.Reference FROM reference_loot_template r LEFT JOIN item_template it '
            f'ON it.entry = r.Item WHERE r.Entry IN ({",".join(["%s"] * len(refs[:10]))}) LIMIT 40',
            tuple(refs[:10]), deadline)
        shared = sorted({r['name'] for r in ref_rows if r['name'] and not int(r['Reference'] or 0)
                         and int(r['Quality'] or 0) >= 2})
        truncated = truncated or len(ref_rows) >= 40 or len(refs) > 10 or any(int(r['Reference'] or 0) for r in ref_rows)
    facts['direct_drops'] = direct[:8]
    if shared:
        facts['shared_table_drops'] = shared[:8]
    partial = truncated or len(direct) > 8 or len(shared) > 8
    notes = ['uncommon or better only; no drop chances; encounter chests and quest-only drops not included']
    if partial:
        notes.append('list shortened or incomplete')
    return [_server('loot', 'partial' if partial else 'found', facts, '; '.join(notes))]
