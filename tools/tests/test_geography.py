"""Map geography for travel questions (chatter_geography) and the guard's use of it.

The R01/R27 review items asked "whats the best way to get to redridge from
here?": before, every route was refused because no route data existed. Now
borders and public transport answer it, and flying stays refused.
"""

from pathlib import Path
import sys

import pytest

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent))

import chatter_geography as geo  # noqa: E402
from chatter_dialogue import fallback_reply, route_line  # noqa: E402
from chatter_factual import check  # noqa: E402
from chatter_knowledge import KnowledgeEngine, detect_intents  # noqa: E402

REDRIDGE_Q = 'whats the best way to get to redridge from here?'


def prompt_for(origin, destination, asked=''):
    return '\n'.join(e.render() for e in geo.route_evidence(origin, destination, asked))


# -- table integrity -------------------------------------------------------------

def test_every_zone_in_the_table_is_named_and_directions_are_compass_points():
    for a, b, direction, _ in geo.BORDERS:
        assert a in geo.NAMES and b in geo.NAMES
        assert direction in geo.OPPOSITE
    for _, a, b, _, side in geo.TRANSPORTS:
        assert a in geo.NAMES and b in geo.NAMES and side in ('Alliance', 'Horde', 'neutral')


def test_no_border_is_listed_twice():
    pairs = [frozenset((a, b)) for a, b, _, _ in geo.BORDERS]
    assert len(pairs) == len(set(pairs))


def test_every_mapped_zone_is_reachable_from_stormwind_and_orgrimmar():
    for start in (1519, 1637):
        missing = [geo.NAMES[z] for z in geo.GRAPH if z != start and geo.path(start, z) is None]
        assert missing == []


_DEG = {'north': 0, 'northeast': 45, 'east': 90, 'southeast': 135, 'south': 180, 'southwest': 225,
        'west': 270, 'northwest': 315}


def test_overall_compass_agrees_with_every_hand_written_border():
    # MAP_BOUNDS comes from the client's WorldMapArea.dbc; the hand table was checked against it.
    for a, b, direction, _ in geo.BORDERS:
        got = geo.compass(a, b)
        if got:
            off = abs(_DEG[got] - _DEG[direction]) % 360
            assert min(off, 360 - off) <= 45, (geo.NAMES[a], geo.NAMES[b], direction, got)


def test_outland_directions_use_the_client_map():
    assert geo.compass(3483, 3521) == 'west'    # Zangarmarsh from Hellfire (old boxes said east)


def test_known_directions():
    assert geo.compass(12, 44) == 'east'        # Redridge from Elwynn
    assert geo.compass(12, 10) == 'south'       # Duskwood from Elwynn
    assert geo.compass(1519, 44) == 'east'      # a city uses its zone
    assert geo.compass(12, 17) == ''            # other continent


# -- reading the question ---------------------------------------------------------

@pytest.mark.parametrize('text, expected', [
    (REDRIDGE_Q, (0, 44, 'redridge')),
    ('how do i get to darkshire from goldshire', (12, 10, 'darkshire')),
    ('best way to booty bay?', (0, 33, 'booty bay')),
    ('where is stonetalon', (0, 406, 'stonetalon')),
    ('how do i get to stormwind city', (0, 1519, 'stormwind city')),
])
def test_question(text, expected):
    assert geo.question(text) == expected


@pytest.mark.parametrize('text', ['redridge was fun', 'lol', 'how do i get gold', 'if you want come along'])
def test_not_a_travel_question(text):
    assert geo.question(text) is None


def test_knowledge_engine_uses_the_askers_zone():
    intents = detect_intents(REDRIDGE_Q)
    assert [i.kind for i in intents] == ['route']
    engine = KnowledgeEngine({'LLMChatter.Knowledge.Enable': '1'}, reader=object())
    found, stats = engine.lookup(intents, world={'zone_id': 1519})
    assert stats['failed'] == 0
    assert found[0].facts['from'] == 'Stormwind City' and found[0].facts['direction'] == 'east'


def test_service_questions_still_win_over_routes():
    assert [i.kind for i in detect_intents('where is the flight master in stormwind?')] == ['npc_service']


# -- records ----------------------------------------------------------------------

def test_stormwind_to_redridge_record():
    record = geo.route_evidence(1519, 44, 'redridge')[0]
    assert record.status == 'found' and record.facts['means'] == ['road']
    assert [s['to'] for s in record.facts['steps']] == ['Elwynn Forest', 'Redridge Mountains']
    assert 'Lakeshire' in record.facts['steps'][-1]['via']
    assert record.facts['flight'] == 'not checked'
    assert len(record.render()) < 900               # fits the DATA budget


def test_unknown_start_asks_where_they_are():
    record = geo.route_evidence(0, 44, 'redridge')[0]
    assert record.facts['from'] == 'unknown' and 'ask where they are' in record.note
    assert 'Elwynn Forest (west)' in record.facts['borders']


def test_longest_routes_fit_the_data_budget():
    worst = max(len(geo.route_evidence(a, b)[0].render()) for a in geo.GRAPH for b in geo.GRAPH if a != b)
    assert worst < 900


# -- factual guard with a geography record ---------------------------------------

@pytest.mark.parametrize('reply', [
    'head east out of elwynn, the road through Eastvale Logging Camp takes you to Lakeshire',
    "redridge is east of here, just leave stormwind and follow the road east",
    'east, past eastvale',
    'not sure, check your map',
])
def test_supported_directions_pass(reply):
    assert check(reply, prompt_for(1519, 44, 'redridge'), REDRIDGE_Q) == ''


@pytest.mark.parametrize('reply, reason', [
    # R27, observed: true direction mixed with a flight the player may not have.
    ('Take the Deeprun Tram to Ironforge, then fly to Lakeshire if you have the flight path.', None),
    ('Take the road east through Duskwood, then north into Redridge.', 'contradicts_evidence'),
    ('just fly there', 'unsupported_specific'),
    ('head west out of elwynn', 'contradicts_evidence'),
    ('take the boat from the harbor', 'unsupported_specific'),
])
def test_unsupported_routes_are_refused(reply, reason):
    got = check(reply, prompt_for(1519, 44, 'redridge'), REDRIDGE_Q)
    assert got if reason is None else got == reason


def test_transport_in_the_record_is_allowed():
    prompt = prompt_for(1537, 1657)
    assert check('take the boat from Menethil Harbor to Auberdine, then the one to Rut\'theran Village',
                 prompt, 'how do i get to darnassus') == ''


def test_false_premise_is_refused_and_true_premise_allowed():
    prompt = prompt_for(1519, 44, 'redridge')
    assert check('yeah, right past duskwood', prompt, 'redridge is right past duskwood right?')
    assert check('yep, east of elwynn', prompt_for(12, 44, 'redridge'), 'redridge is east of elwynn right?') == ''


def test_without_a_record_the_old_refusal_stands():
    assert check('head east out of elwynn', '', REDRIDGE_Q) == 'unsupported_travel'


# -- deterministic fallback -------------------------------------------------------

def test_fallback_gives_directions_from_the_record():
    line = fallback_reply(geo.route_evidence(1519, 44, 'redridge'))
    assert 'east into Redridge Mountains' in line and 'fly' not in line
    assert check(line, prompt_for(1519, 44, 'redridge'), REDRIDGE_Q) == ''


def test_fallback_asks_when_the_start_is_unknown():
    assert route_line(geo.route_evidence(0, 44, 'redridge')[0].facts).endswith('where are you?')


def test_fallback_town_answer():
    assert route_line(geo.route_evidence(12, 10, 'darkshire')[0].facts) == 'Darkshire is in Duskwood, south into Duskwood'
