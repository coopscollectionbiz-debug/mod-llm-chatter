"""More grounded knowledge and the review's behaviour fixes (2026-11-29).

Leveling advice from the asker's level and faction, dungeon entrances, route
safety and discovered flight points, the bots' own character facts, live world
events, and the review items P3 (guild), P7 (General) and slow short replies.
"""

from pathlib import Path
import re
import sys

TESTS = Path(__file__).resolve().parent
TOOLS = TESTS.parent
SRC = TOOLS.parent / 'src'
sys.path.insert(0, str(TOOLS))

import chatter_factual as factual  # noqa: E402
import chatter_instances as instances  # noqa: E402
import chatter_profile as profile  # noqa: E402
from chatter_knowledge import KnowledgeEngine, detect_intents  # noqa: E402


class Reader:
    """Answers SELECTs from canned rows keyed by a table name in the SQL."""

    def __init__(self, tables):
        self.tables = tables

    def query(self, sql, params=(), deadline=None):
        for table, rows in self.tables.items():
            if table in sql:
                return rows(params) if callable(rows) else rows
        return []

    def revision(self):
        return 'test'


def _engine(world_rows=None, char_rows=None):
    profile.reset()
    import chatter_world_state
    chatter_world_state.reset()
    return KnowledgeEngine({}, reader=Reader(world_rows or {}), char_reader=Reader(char_rows or {}))


# -- leveling advice ----------------------------------------------------------------

def test_review_r25_question_gets_leveling_advice():
    assert [(i.kind, i.extra) for i in detect_intents('does anyone know a good leveling spot around 20?')] == \
        [('zone_levels', {'level': 20})]


def test_own_level_and_faction_fill_in_the_advice():
    engine = _engine(char_rows={'FROM characters': [{'guid': 7, 'level': 22, 'race': 2, 'taximask': ''}]})
    found, _ = engine.lookup(detect_intents('where should i level?'), world={'asker': 'Orc'})
    facts = found[0].facts
    zones = [z['zone'] for z in facts['zones']]
    assert facts['level'] == 22 and facts['faction'] == 'Horde' and facts['level_source']
    assert 'The Barrens' in zones and 'Redridge Mountains' not in zones and 'Duskwood' not in zones


def test_unknown_level_asks_instead_of_guessing():
    record = instances.lookup_zone_levels({'level': 0, 'own_level': True})[0]
    assert record.status == 'partial' and 'ask what level' in record.note


def test_corrected_zone_table():
    from chatter_constants import ZONE_LEVELS
    assert ZONE_LEVELS[10] == (18, 30) and ZONE_LEVELS[44] == (15, 25)       # Duskwood, Redridge
    assert ZONE_LEVELS[3521] == (60, 64) and ZONE_LEVELS[3518] == (64, 67)   # Zangarmarsh, Nagrand


# -- dungeon entrances --------------------------------------------------------------

def test_entrance_table_matches_the_realm_portal_continents():
    from chatter_geography import MAP_BOUNDS
    from chatter_taxi_data import ENTRANCE_CONTINENTS
    checked = 0
    for instance_map, (zone, _place) in instances.ENTRANCES.items():
        if instance_map in ENTRANCE_CONTINENTS and zone in MAP_BOUNDS:
            assert MAP_BOUNDS[zone][0] in ENTRANCE_CONTINENTS[instance_map], instance_map
            checked += 1
    assert checked >= 60


def test_location_answer_and_premise():
    record = instances.lookup_dungeon_location('Deadmines')[0]
    assert record.facts['zone'] == 'Westfall' and 'Moonbrook' in record.facts['entrance']
    text = record.render()
    assert factual.check('under moonbrook in westfall', text, 'where is the deadmines entrance?') == ''
    assert factual.check('yeah, duskwood', text, 'deadmines is in duskwood right?') == 'unsupported_premise'


# -- route safety and flight points --------------------------------------------------

def _mask(*nodes):
    words = [0, 0, 0, 0]
    for n in nodes:
        words[(n - 1) // 32] |= 1 << ((n - 1) % 32)
    return ' '.join(str(w) for w in words)


def test_route_safety_and_flight_plan_from_the_askers_own_nodes():
    from chatter_geography import route_evidence
    route = route_evidence(12, 44, '')[0]                    # Elwynn -> Redridge
    human = {'name': 'Hum', 'level': 30, 'race': 1, 'faction': 'Alliance', 'nodes': profile.known_nodes(_mask(2, 5))}
    safety, flights = profile.travel_evidence(route, human)
    assert 'level_warning' not in safety.facts and 'hostile_territory' not in safety.facts
    assert flights.audience == 'party' and flights.facts['can_fly'] is True
    assert flights.facts['route'] == ['Stormwind, Elwynn', 'Lakeshire, Redridge']     # TaxiPath (2, 5)
    # Whisper: the asker's own private audience; never General, Guild or /say.
    whisper = profile.travel_evidence(route, human, 'private')[1]
    assert whisper.audience == 'private' and not whisper.allowed_for('public') and not whisper.allowed_for('guild')
    # Low level, opposite faction: warnings, and no usable Alliance flight master.
    orc = {'name': 'Orc', 'level': 12, 'race': 2, 'faction': 'Horde', 'nodes': profile.known_nodes(_mask(2, 5))}
    safety, flights = profile.travel_evidence(route, orc)
    assert 'level_warning' in safety.facts and safety.facts['hostile_territory'] == ['Redridge Mountains']
    assert flights.facts['can_fly'] is False


def test_flight_plan_cases():
    stormwind_only = {'faction': 'Alliance', 'nodes': {2}}
    assert profile.flight_plan(stormwind_only, 'Stormwind City', 'Redridge Mountains')['reason'] == \
        'no discovered flight point in Redridge Mountains'
    # Both endpoints discovered, no connection through discovered nodes (another continent).
    split = {'faction': 'Alliance', 'nodes': {2, 26}}
    plan = profile.flight_plan(split, 'Elwynn Forest', 'Darkshore')
    assert plan['can_fly'] is False and plan['reason'] == 'no connection through discovered flight points'
    multi = {'faction': 'Alliance', 'nodes': {2, 4, 5}}     # Stormwind, Sentinel Hill, Lakeshire
    assert profile.flight_plan(multi, 'Westfall', 'Redridge Mountains')['can_fly'] is True


def test_flying_advice_is_checked_against_the_plan():
    from chatter_geography import route_evidence
    route = route_evidence(12, 44, '')[0]
    alone = {'name': 'Hum', 'level': 30, 'race': 1, 'faction': 'Alliance', 'nodes': {2}}
    text = '\n'.join(e.render() for e in [route] + profile.travel_evidence(route, alone))
    assert factual.check('just fly to lakeshire', text, 'how do i get to redridge from elwynn?') == \
        'unsupported_specific'
    assert factual.check('east along the road to lakeshire', text, 'how do i get to redridge from elwynn?') == ''
    both = dict(alone, nodes={2, 5})
    text = '\n'.join(e.render() for e in [route] + profile.travel_evidence(route, both))
    assert factual.check('fly from stormwind to lakeshire', text, 'how do i get to redridge from elwynn?') == ''


# -- the bot's own character ---------------------------------------------------------

def test_self_profile_from_the_characters_rows():
    engine = _engine(char_rows={
        'character_skills': [{'skill': 197, 'value': 150, 'max': 150}],
        'FROM characters': [{'name': 'Aliss', 'level': 24, 'race': 1, 'class': 8, 'zone': 40}]})
    found, _ = engine.lookup(detect_intents('what level are you?'), world={'speaker_guid': 9})
    facts = found[0].facts
    assert found[0].kind == 'self_profile' and facts['level'] == 24 and facts['professions'] == ['Tailoring 150/150']
    text = found[0].render()
    assert factual.check('24 mage, tailoring 150', text, 'what level are you?') == ''
    assert factual.check('im 30 lol', text, 'what level are you?') == 'unsupported_state'
    assert factual.check('yeah lots', text, 'do you have mining?') == 'unsupported_state'


def test_review_r10_invented_alt_is_dropped_at_the_sink():
    assert profile.self_claim_reason('Not really relevant to my level 30 alt yet.', 30) == 'self_alt'
    assert profile.self_claim_reason("i'm level 12 lol", 30) == 'self_level'
    assert profile.self_claim_reason("i'm level 30, almost done", 30) == ''
    sink = (TOOLS / 'chatter_db.py').read_text(encoding='utf-8')
    assert 'self_claim_reason(message, *_bot_facts(db, bot_guid))' in sink
    # Staging: a nearby-object remark answered a tailoring question with "Just blacksmithing,
    # sorry." from a bot with no professions.
    assert profile.self_claim_reason('Just blacksmithing, sorry.', 80, []) == 'self_profession'
    assert profile.self_claim_reason("No, I don't have any professions.", 80, []) == ''
    assert profile.self_claim_reason('my tailoring is 150', 24, ['Tailoring']) == ''
    assert profile.self_claim_reason('need a blacksmith?', 24, []) == ''
    assert profile.self_claim_reason('Just blacksmithing, sorry.', 80, None) == ''


# -- world events --------------------------------------------------------------------

import datetime as _dt  # noqa: E402

_NOW = _dt.datetime(2026, 11, 29, 22, 0, 0)


def _mirror(*ids, marker_age=30):
    rows = [{'event_id': i, 'started_at': _NOW, 'db_now': _NOW} for i in ids]
    if marker_age is not None:
        rows.insert(0, {'event_id': 0, 'started_at': _NOW - _dt.timedelta(seconds=marker_age), 'db_now': _NOW})
    return rows


def test_live_event_calendar_answers_and_checks():
    engine = _engine(world_rows={'game_event': [{'eventEntry': 4, 'description': 'Darkmoon Faire (Elwynn Forest)',
                                                 'holiday': 374}]},
                     char_rows={'llm_chatter_active_events': _mirror(4)})
    found, _ = engine.lookup(detect_intents('is the faire up?'), world={})
    facts = found[0].facts
    assert facts['asked_active'] and facts['active_now'] == ['Darkmoon Faire (Elwynn Forest)']
    text = found[0].render()
    assert factual.check('yeah its up, in elwynn', text, 'is the faire up?') == ''
    assert factual.check('yeah, until sunday', text, 'is the faire up?') == 'unsupported_event'
    assert factual.check('nope', text, 'is the faire up?') == 'unsupported_event'


def test_fresh_empty_snapshot_means_nothing_running():
    engine = _engine(char_rows={'llm_chatter_active_events': _mirror()})
    record = engine.lookup(detect_intents('is the faire up?'), world={})[0][0]
    assert record.status == 'found' and record.facts['asked_active'] is False


def test_unknown_mirror_state_keeps_the_refusal():
    import chatter_world_state
    for rows, state in (([], 'uninitialized'), (_mirror(4, marker_age=600), 'stale')):
        engine = _engine(world_rows={'game_event': [{'eventEntry': 4, 'description': 'Darkmoon Faire (Elwynn Forest)',
                                                     'holiday': 374}]},
                         char_rows={'llm_chatter_active_events': rows})
        record = engine.lookup(detect_intents('is the faire up?'), world={})[0][0]
        assert record.status == 'unavailable' and state in record.note, state
        # Idle chatter cannot promote a stale or unknown event either.
        assert chatter_world_state.ambient_hint(engine.char_reader, engine.reader) == ''
        text = record.render()
        assert factual.check('yeah its up', text, 'is the faire up?') == 'unsupported_event'


def test_worldserver_mirrors_active_events():
    world = (SRC / 'LLMChatterWorld.cpp').read_text(encoding='utf-8')
    assert 'sGameEventMgr->GetActiveEventList()' in world and 'SnapshotActiveGameEvents();' in world
    assert world.count('MirrorActiveGameEvent(eventId, true);') == 1       # OnStart (snapshot is one transaction)
    assert 'MirrorActiveGameEvent(eventId, false);' in world
    assert 'CharacterDatabase.CommitTransaction(trans);' in world
    assert 'HeartbeatActiveGameEvents(time(nullptr));' in world and 'VALUES (0, NOW())' in world
    sql = (TOOLS.parent / 'data' / 'sql' / 'characters' / 'updates' / '20261129_active_world_events.sql')
    assert 'llm_chatter_active_events' in sql.read_text(encoding='utf-8')


# -- review behaviour fixes -----------------------------------------------------------

def test_p3_guild_answer_gets_no_bot_turn_and_one_bot_after():
    guild = (SRC / 'LLMChatterGuild.cpp').read_text(encoding='utf-8')
    hook = guild[guild.index('void HandleGuildPlayerMessage('):]
    assert hook.index('GuildHumanAnswerTurn(') < hook.index('GetEligibleGuildBots(')
    assert 'PartyLineResolves(' in guild and '"human_answered_recently"' in guild.replace('R"(', '"')
    bridge = (TOOLS / 'chatter_guild_player.py').read_text(encoding='utf-8')
    assert re.search(r"extra\.get\('human_answered_recently'\):\s+#[^\n]*\n\s+#[^\n]*\n\s+topology, responder_count = "
                     r"'single', 1", bridge)


def test_p7_clear_general_questions_skip_the_chance_roll():
    player = (SRC / 'LLMChatterPlayer.cpp').read_text(encoding='utf-8')
    assert 'LLMChatterSayTurnPolicy::IsSayQuestion(unpunctuated)' in player
    assert re.search(r'uint32 chance = \(clearQuestion \|\| inThread\)\s*\?\s*100', player)


def test_nearby_remarks_wait_for_a_live_party_conversation():
    nearby = (SRC / 'LLMChatterNearby.cpp').read_text(encoding='utf-8')
    assert nearby.index('PartyHumanSpokeRecently(group, 30)') < nearby.index('"bot_group_nearby_object"')
    shared = (SRC / 'LLMChatterShared.cpp').read_text(encoding='utf-8')
    helper = shared[shared.index('bool PartyHumanSpokeRecently('):]
    assert 'ReactiveHumanSpokeWithin(PartyReactiveAudience(group, slot.guid), seconds)' in helper[:900]


def test_short_replies_type_quickly():
    from chatter_shared import responsive_typing_delay
    assert all(responsive_typing_delay(3) <= 2.0 for _ in range(50))      # "yep"
    assert all(responsive_typing_delay(400) == 6.0 for _ in range(5))
