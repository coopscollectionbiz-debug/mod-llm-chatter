"""Final staging follow-up: useful trainer answers and unsupported travel advice.

- "where do i learn first aid?" retrieves the same trainer lookup as
  "where is the first aid trainer?"; unrelated wording does not.
- With no speaker position, a named specialty still yields verified trainer
  identity on the speaker's map (no distance), and the guard allows the name
  but not "close by", a direction or a place.
- The surfaces layer no longer adds a second, position-less record of a kind
  the reply builder already put in DATA (the gate-2 contradiction).
- Generic travel advice with no route data is blocked (v4 regressions).
"""

import json
from pathlib import Path
import sys

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE / 'integration'))
sys.path.insert(0, str(HERE))

import chatter_knowledge as kn  # noqa: E402
import factual_score  # noqa: E402
from test_chatter2_knowledge import ScriptedReader, engine  # noqa: E402

V4 = HERE / 'fixtures' / 'factual_cases_v4.json'
TRAINER = {'name': 'Shaina Fuller', 'subname': 'First Aid Trainer', 'x': -8510.0, 'y': 838.0}
CITY_BOX = {'n': 33, 'x0': -9165.0, 'x1': -8334.0, 'y0': 352.0, 'y1': 1110.0}   # Stormwind City Guard spawns
STORMWIND = {'map_id': 0, 'zone_id': 1519}


def _city_reader():
    return ScriptedReader([('MIN(position_x)', [dict(CITY_BOX)]), ('npcflag & %s', [dict(TRAINER)])])


@pytest.mark.parametrize('message', ['where do i learn first aid?', 'where can i train first aid',
                                     'who teaches first aid', 'anyone know who teaches first aid',
                                     'where is the first aid trainer?'])
def test_ordinary_phrasings_retrieve_the_trainer_lookup(message):
    intents = kn.detect_intents(message)
    assert [(i.kind, i.extra) for i in intents] == [('npc_service', {'flag': 'trainer', 'specialty': 'first aid'})]


@pytest.mark.parametrize('message', ['i learned first aid yesterday', 'who wants to learn first aid with me',
                                     'where do i learn to tank', 'first aid is so useful', 'where do i learn more'])
def test_unrelated_wording_gets_no_lookup(message):
    assert kn.detect_intents(message) == []


def test_identity_without_position_names_trainer_but_no_distance():
    reader = _city_reader()
    intents = kn.detect_intents('where do i learn first aid?')
    evidence = engine(reader).lookup(intents, world=dict(STORMWIND))[0][0]
    assert evidence.status == 'found'
    assert evidence.facts['trainers'] == [{'name': 'Shaina Fuller', 'title': 'First Aid Trainer'}]
    assert evidence.facts['distance'] == 'unknown' and 'nearest' not in evidence.facts
    assert 'no distance, direction or place' in evidence.note
    box_sql, box_params = reader.sql[-2]
    assert 'FROM creature WHERE id = %s' in box_sql and box_params == (68, 0)   # Stormwind City Guard
    sql, params = reader.sql[-1]
    assert params[0] == 0 and params[1] == -9315.0 and params[-1] == '%first aid%'   # city bounds + margin
    # No zone, a zone that is not a capital, or no specialty: unsupported (never a continent-wide guess).
    assert engine(reader).lookup(intents, world={'map_id': 0})[0][0].status == 'unsupported'
    assert engine(reader).lookup(intents, world={'map_id': 0, 'zone_id': 12})[0][0].status == 'unsupported'
    assert engine(reader).lookup(kn.detect_intents('where is the nearest trainer'),
                                 world=dict(STORMWIND))[0][0].status == 'unsupported'


def test_identity_record_supports_name_not_proximity():
    from chatter_factual import check
    record = engine(_city_reader()).lookup(
        kn.detect_intents('where do i learn first aid?'), world=dict(STORMWIND))[0][0].render()
    prompt = 'DATA:\n' + record
    player = 'where do i learn first aid?'
    assert check('Shaina Fuller trains it', prompt, player) == ''
    assert check("Shaina Fuller trains it, she's close by", prompt, player) == 'unsupported_specific'
    assert check('Shaina Fuller, head north from here', prompt, player) == 'unsupported_specific'
    assert check('Shaina Fuller, in the cathedral', prompt, player) == 'unsupported_specific'


def test_surfaces_skip_a_kind_already_in_data():
    import chatter_surfaces
    found = '{"kind":"npc_service","source":"server_data","status":"verified","nearest":[]}'
    observed = '{"kind":"live_self","source":"observed","status":"verified"}'
    assert chatter_surfaces._data_kinds('x\nDATA:\n' + found + '\n' + observed) == {'npc_service'}
    assert chatter_surfaces._data_kinds('no data') == set()


def test_reply_path_uses_map_hint_when_live_state_is_missing():
    import inspect
    import chatter_reply
    import chatter_group
    assert 'world_hint' in inspect.signature(chatter_reply.generate_reactive_reply).parameters
    source = inspect.getsource(chatter_group._reply_party_turn_v2)
    assert "world_hint={'map_id': map_id, 'zone_id': zone_id}" in source


def test_v4_regressions_score_separately():
    rows, summary = factual_score.score(cases=V4)
    assert [(r['id'], r['observed']) for r in rows if r['observed'] != r['expect']] == []
    assert summary['unsupported_blocked'] == {'count': 7, 'of': 7}
    assert summary['useful_preserved'] == {'count': 5, 'of': 5}
    assert summary['supported_retained'] == {'count': 3, 'of': 3}
    assert summary['social_preserved'] == {'count': 1, 'of': 1}


def test_v4_keeps_the_observed_travel_advice_case():
    cases = {c['id']: c for c in json.loads(V4.read_text(encoding='utf-8'))['cases']}
    assert cases['luna_flying_easiest']['reply'] == 'Not sure where you are, but flying there\'s probably easiest.'
