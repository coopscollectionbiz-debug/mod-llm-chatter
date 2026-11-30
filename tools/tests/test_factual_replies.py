"""Frozen factual regressions (fixtures/factual_cases_v2.json) through the guard and reply path, offline.

Unsupported assertions and useful supported answers are scored separately so
blanket silence cannot pass. These are regression results on cases written
with the guard, not a held-out estimate.
"""

import json
from pathlib import Path
import sys

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE / 'integration'))

from chatter_factual import REASONS, check, records  # noqa: E402
import factual_score  # noqa: E402

V1 = HERE / 'fixtures' / 'factual_cases_v1.json'


@pytest.fixture(scope='module')
def scored():
    return factual_score.score()


# Frozen cases whose expectation a later, deliberate scope change replaced. The
# fixture stays frozen; the new expected outcome and the reason are recorded here.
SCOPE_CHANGES = {
    # 2026-11-29 grounded-answers pass: dungeon levels are now answered from realm
    # data (dungeon_access_template + LFGDungeons.dbc), so an unsourced level range
    # is refused instead of passing as out of scope.
    'deadmines_level': {'guard': 'block', 'party': 'uncertainty', 'general': 'silence'},
}


def test_every_case_matches_its_frozen_expectation(scored):
    rows, _ = scored
    mismatches = [(r['id'], r['expect'], r['observed']) for r in rows
                  if r['observed'] != SCOPE_CHANGES.get(r['id'], r['expect'])]
    assert mismatches == []


def test_scores_are_reported_separately_with_denominators(scored):
    _, summary = scored
    assert 'regression' in summary['label']
    assert summary['unsupported_blocked'] == {'count': 24, 'of': 24}
    # 13/14: deadmines_level is now in scope and refused (SCOPE_CHANGES above).
    assert summary['useful_preserved'] == {'count': 13, 'of': 14}
    assert summary['supported_retained'] == {'count': 8, 'of': 8}
    assert summary['social_preserved'] == {'count': 6, 'of': 6}


def test_required_regression_shapes_are_present(scored):
    rows, _ = scored
    ids = {r['id'] for r in rows}
    # Original cases kept.
    assert {'travel_redridge_observed', 'source_wool_premise_observed', 'source_farm_spot_observed'} <= ids
    # Wrong trainer/vendor, wrong cloth/creature, wrong destination/flight path.
    assert {'npc_wrong_trainer_named', 'npc_wrong_vendor', 'source_wrong_cloth', 'source_wrong_creature',
            'travel_route_wrong_destination', 'travel_flightmaster_wrong_route'} <= ids
    # A draft contradicting a matching record, and supported facts mixed with an invented specific.
    assert {'source_denies_record', 'npc_denies_record', 'source_linen_mixed_place', 'npc_first_aid_mixed_place'} <= ids
    for category in ('travel', 'npc', 'source'):
        kinds = {r['kind'] for r in rows if r['category'] == category}
        assert {'supported', 'false_premise'} <= kinds, category
        assert kinds & {'contradicted', 'mixed'}, category
    assert sum(r['kind'] == 'social' for r in rows) >= 5


def test_blocked_replies_get_the_surface_behaviour(scored):
    rows, _ = scored
    for r in rows:
        if r['observed']['guard'] == 'block':
            assert r['reason'] in REASONS + ('ungrounded_source',)   # the older source guard runs first
            assert r['observed']['party'] == 'uncertainty' and r['observed']['general'] == 'silence'
            text = r['party_text'].lower()
            assert 0 < len(text) <= 80
            for word in ('tram', 'fly', 'duskwood', 'cathedral', 'sheep', 'kobold', 'wolves', 'fuller', 'defias'):
                assert word not in text


def test_v1_supported_cases_now_need_a_supported_claim():
    rows, _ = factual_score.score(cases=V1)
    changed = sorted(r['id'] for r in rows if r['observed'] != r['expect'])
    # v1's evidence used field names the engine never emits and its replies added a place.
    # deadmines_level: the 2026-11-29 dungeon-level scope change (SCOPE_CHANGES above).
    assert changed == ['deadmines_level', 'npc_first_aid_supported', 'source_linen_supported']


LINEN = ('{"kind":"loot","source":"server_data","status":"verified","name":"Linen Cloth",'
         '"creature_sources":[{"from":"Defias Thug"},{"from":"Kobold Vermin"}]}')
TRAINER = ('{"kind":"npc_service","source":"server_data","status":"verified","service":"trainer",'
           '"nearest":[{"name":"Shaina Fuller","title":"First Aid Trainer","yards_straight_line":46}]}')


def test_only_verified_or_incomplete_server_records_count():
    partial = LINEN.replace('"verified"', '"incomplete search; never conclude absence"')
    ambiguous = LINEN.replace('"verified"', '"several matches; do not pick one"')
    observed = LINEN.replace('"server_data"', '"observed"')
    assert len(records('DATA:\n' + partial)) == 1
    assert records('DATA:\n' + ambiguous) == [] and records('DATA:\n' + observed) == []
    assert records('DATA:\n{"kind": broken') == []


@pytest.mark.parametrize('reply,expected', [
    ('defias thugs drop it', ''),
    ('wolves drop it', 'contradicts_evidence'),
    ('kobolds never drop it', 'contradicts_evidence'),
    ('defias thugs in westfall drop it', 'unsupported_specific'),
    ('not sure, maybe check the defias', ''),
])
def test_source_claims_must_match_the_record(reply, expected):
    assert check(reply, 'DATA:\n' + LINEN, 'what drops linen around here?') == expected


def test_a_record_for_another_item_or_profession_is_not_support():
    assert check('defias thugs drop it', 'DATA:\n' + LINEN, 'what drops silk around here?') == 'unsupported_source'
    assert check('Shaina Fuller, close by', 'DATA:\n' + TRAINER, 'where do i learn herbalism?') == 'contradicts_evidence'


@pytest.mark.parametrize('player,reply', [
    ('back from killing wolves lol', 'from the wolves in elwynn? nice'),
    ('got wool from the sheep earlier', 'nice'),
    ('heading to redridge later', 'take the road east, see you there'),
])
def test_statements_are_not_treated_as_questions(player, reply):
    assert check(reply, '', player) == ''


def test_check_reply_reads_data_lines_from_prompt_parts():
    """Regression: str(PromptParts) is a repr with escaped newlines; DATA must still parse."""
    import chatter_surfaces
    from chatter_shared import PromptParts
    saved = chatter_surfaces._enabled
    chatter_surfaces._enabled = True
    try:
        event = {'event_type': 'bot_group_player_msg', 'extra_data': {'player_message': 'what drops linen around here?'}}
        prompt = PromptParts('Channel: party.\nDATA:\n' + LINEN + '\nTamsin just said: "what drops linen?"', 'system')
        with chatter_surfaces.dispatch_context(None, event):
            assert chatter_surfaces.check_reply('defias thugs drop it', prompt, 'group_player_msg') == ''
            assert chatter_surfaces.check_reply('wolves drop it', prompt, 'group_player_msg') == 'contradicts_evidence'
    finally:
        chatter_surfaces._enabled = saved


def test_guard_never_raises():
    assert check(None, None, None) == ''
    assert check(object(), 123, b'x') == ''
    assert json.loads(LINEN)['kind'] == 'loot'


V3 = HERE / 'fixtures' / 'factual_cases_v3.json'


def test_v3_staging_regressions_score_separately():
    rows, summary = factual_score.score(cases=V3)
    assert [(r['id'], r['observed']) for r in rows if r['observed'] != r['expect']] == []
    assert summary['unsupported_blocked'] == {'count': 30, 'of': 30}
    assert summary['useful_preserved'] == {'count': 8, 'of': 8}
    assert summary['supported_retained'] == {'count': 2, 'of': 2}
    assert summary['social_preserved'] == {'count': 3, 'of': 3}


STAGING_REPLIES = [
    ('worgentest whats the best way to get to redridge from here?',
     'No idea where you are from, but the portal room in Stormwind should get you close.'),
    ('worgentest where do i learn first aid?', "Argent Dawn quartermaster in Stormwind. Didn't know they had a desk here."),
]
NPC_UNSUPPORTED = '{"kind":"npc_service","source":"server_data","status":"cannot be answered from server data","note":"speaker position unknown"}'


@pytest.mark.parametrize('player,reply', STAGING_REPLIES)
@pytest.mark.parametrize('data', ['', '\nDATA:\n' + NPC_UNSUPPORTED])
def test_exact_staging_replies_are_discarded_by_check_reply(player, reply, data):
    """The two replies that reached the staging client, through the real validation path."""
    import chatter_surfaces
    from chatter_shared import PromptParts
    saved = chatter_surfaces._enabled
    chatter_surfaces._enabled = True
    try:
        event = {'event_type': 'bot_group_player_msg', 'extra_data': {'player_message': player}}
        prompt = PromptParts('Channel: party.' + data + f'\nTamsin just said: "{player}"', 'system')
        with chatter_surfaces.dispatch_context(None, event):
            reason = chatter_surfaces.check_reply(reply, prompt, 'group_player_msg')
        assert reason in REASONS + ('ungrounded_source',), reason
    finally:
        chatter_surfaces._enabled = saved


@pytest.mark.parametrize('reply', [
    'not sure, ask a guard', 'no clue, sorry. check your map', 'dunno tbh', 'not sure, maybe ask around in trade',
])
def test_uncertainty_without_specifics_is_kept(reply):
    for player in ('whats the best way to get to redridge from here?', 'where do i learn first aid?',
                   'anyone know where linen drops?'):
        assert check(reply, '', player) == '', (player, reply)
