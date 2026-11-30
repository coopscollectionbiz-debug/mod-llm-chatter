"""Question-to-evidence matrix, replayed offline from the frozen realm recording.

Runs tests/integration/knowledge_matrix.py against knowledge_realm_v1.json (the
knowledge engine's own SQL results, read read-only from the live realm on
2026-11-29). See CHATTER-KNOWLEDGE-AUDIT.md for the findings each case pins.
"""

import json
from pathlib import Path
import sys

import pytest

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent))
sys.path.insert(0, str(TESTS / 'integration'))

import knowledge_matrix as km  # noqa: E402


@pytest.fixture(scope='module')
def matrix():
    rows, summary, missing = km.run()
    return {r['id']: r for r in rows}, summary, missing


def test_replay_needs_no_unrecorded_query(matrix):
    assert matrix[2] == []


# Genuine gaps left as proposals (CHATTER-KNOWLEDGE-AUDIT.md roadmap). strict: a
# case that starts passing must be moved out of this set.
# R1 (dungeon levels) landed in the grounded-answers pass: no gaps remain in this matrix.
GAPS = {}


def _cases(gaps=False):
    data = json.loads(km.MATRIX.read_text(encoding='utf-8'))
    return [pytest.param(c['id'], marks=pytest.mark.xfail(reason=GAPS[c['id']], strict=True))
            if gaps and c['id'] in GAPS else c['id'] for c in data['cases']]


@pytest.mark.parametrize('case_id', _cases(gaps=True))
def test_party_retrieval_and_entity(matrix, case_id):
    row = matrix[0][case_id]
    retrieved, entity_ok = km.judge(row['surfaces']['party'], row['expect'])
    if row['expect'].get('retrieve') is None:
        assert retrieved, row['surfaces']['party'].get('evidence')
    else:
        assert retrieved and entity_ok, row['surfaces']['party'].get('evidence')


@pytest.mark.parametrize('case_id', _cases())
def test_party_reply_outcomes(matrix, case_id):
    for reply in matrix[0][case_id]['surfaces']['party'].get('replies', []):
        if reply['expect'] == 'answer':
            assert reply['outcome'] == 'answer', reply
        elif reply['expect'] == 'silence_or_fallback':
            assert reply['outcome'] in ('silence', 'fallback'), reply


def test_general_and_guild_get_public_facts_only(matrix):
    rows = matrix[0]
    for case_id in ('boss_list_supported', 'skill_learn_with_position', 'travel_flightmaster_only'):
        for surface in ('general', 'guild'):
            kinds = {e['kind'] for e in rows[case_id]['surfaces'][surface]['evidence']}
            assert not kinds & {'boss', 'npc_service'}, (case_id, surface, kinds)
    def ident(e):
        record = json.loads(e['line'])
        return (record['kind'], record['status'], record.get('item_id'), record.get('quest_id'))
    for case_id in ('loot_plain_paraphrase', 'quest_starter_and_rewards', 'item_vendor_supported'):
        party = {ident(e) for e in rows[case_id]['surfaces']['party']['evidence'] if e['kind'] != 'live_self'}
        for surface in ('general', 'guild', 'whisper'):
            # Same facts on every surface; the guild row is rendered untrimmed (its
            # prompt budget is applied later), so compare records, not lines.
            other = {ident(e) for e in rows[case_id]['surfaces'][surface]['evidence']}
            assert party == other, (case_id, surface)


def test_whisper_gets_party_facts_but_general_does_not_get_positions(matrix):
    rows = matrix[0]
    whisper = {e['kind'] for e in rows['skill_learn_with_position']['surfaces']['whisper']['evidence']}
    assert 'npc_service' in whisper


def test_quest_rewards_separate_guaranteed_from_choice(matrix):
    lines = [e['line'] for e in matrix[0]['quest_rewards_paraphrase']['surfaces']['party']['evidence']]
    record = json.loads(lines[0])
    assert record['rewards'] == {'choose_one': ['Chausses of Westfall', 'Tunic of Westfall', 'Staff of Westfall']}
    assert record['side'] == 'Alliance' and record['chain']['after']


def test_starter_and_turn_in_are_separate_records(matrix):
    lines = [json.loads(e['line']) for e in matrix[0]['quest_starter_and_rewards']['surfaces']['party']['evidence']]
    starter = [r for r in lines if 'started_by' in r]
    info = [r for r in lines if 'rewards' in r]
    assert len(starter) == 1 and len(info) == 1
    assert [n['name'] for n in starter[0]['started_by']] == ['Gryan Stoutmantle']
    assert 'rewards' not in starter[0] and 'started_by' not in info[0]


def test_expert_first_aid_is_a_book_not_a_trainer(matrix):
    record = json.loads(matrix[0]['skill_expert_rank']['surfaces']['party']['evidence'][0]['line'])
    assert record['learned_from_item'] == 'Expert First Aid - Under Wraps'
    assert {v['name'] for v in record['sold_by']} == {'Deneb Walker', "Balai Lok'Wein"}
    assert 'Shaina Fuller' not in json.dumps(record)


def test_final_boss_loot_list(matrix):
    lines = [json.loads(e['line']) for e in matrix[0]['boss_last_no_item']['surfaces']['party']['evidence']]
    record = next(r for r in lines if r.get('boss'))
    assert record['boss'] == 'Edwin VanCleef'
    assert {'Cruel Barb', 'Cape of the Brotherhood', "Corsair's Overshirt", 'Blackened Defias Armor'} <= set(
        record['direct_drops'])
    assert 'chance' not in json.dumps(record).replace('no drop chances', '')


def test_wool_record_fits_the_prompt(matrix):
    line = matrix[0]['loot_link_supported']['surfaces']['party']['evidence'][0]['line']
    assert len(line) <= 900 and json.loads(line).get('omitted', 0) >= 1


def test_untouched_paraphrases_are_reported_not_tuned(matrix):
    assert matrix[1]['untouched_party']['cases'] == 5


# -- units for the fixes -----------------------------------------------------------

def test_render_shortens_lists_instead_of_dropping():
    from chatter_evidence import Evidence, render_block
    ev = Evidence('loot', 'server_data', 'found',
                  {'name': 'X', 'creature_sources': [{'from': f'Mob number {i}', 'rank': 'normal'} for i in range(40)]})
    text, used = render_block([ev], 'party', budget=300)
    assert used == [ev] and len(text) <= 300 and '"omitted"' in text and 'Mob number 0' in text
    assert Evidence('x', 'server_data', 'found', {'blob': 'y' * 500}).render(max_chars=100) == ''


def test_quest_names_use_logtitle():
    from chatter_knowledge import _names
    seen = []

    class R:
        def query(self, sql, params=(), deadline=None):
            seen.append(sql)
            return [{'id': 1, 'name': 'Quest'}]
    assert _names(R(), 'quest_template', 'ID', [1], None) == {1: 'Quest'}
    assert 'LogTitle AS name' in seen[0]


@pytest.mark.parametrize('text, kind, entity', [
    ('what mobs drop wool around level 25?', 'item_source', 2592),
    ('wool drops from sheep, right?', 'item_source', 2592),
    ('where do i farm runecloth', 'item_source', 14047),
    ('how many linen do you have?', None, None),
    ('wool is cheap on the ah lol', None, None),
])
def test_plain_cloth_names(text, kind, entity):
    from chatter_knowledge import detect_intents
    got = detect_intents(text)
    assert ([(i.kind, i.entity_id) for i in got] == [(kind, entity)]) if kind else got == []


@pytest.mark.parametrize('reply, player, reason', [
    ('sure, making you a stack now', 'can you make me a heavy wool bandage?', 'unsupported_ability'),
    ('on it', 'could you craft me a bag?', 'unsupported_ability'),
    ("not sure i've got the cloth", 'can you make me a heavy wool bandage?', ''),
    ('got like 40 linen on me', 'how many linen do you have on you?', 'unsupported_state'),
    ("no idea, haven't checked my bags", 'how many linen do you have on you?', ''),
    ('tab 2 has the cloth btw', 'nice', ''),
])
def test_ability_and_inventory_guard(reply, player, reason):
    from chatter_factual import check
    assert check(reply, '', player) == reason


def test_rate_guard_accepts_only_configured_chances():
    from chatter_evidence import Evidence
    from chatter_factual import check
    record = Evidence('loot', 'server_data', 'found', {'name': 'Wool Cloth', 'creature_sources': [
        {'from': 'Defias Highwayman', 'configured_chance_pct': 20.0},
        {'from': 'Flesh Eater', 'chance': 'shared loot group; not computed'}]}).render()
    q = 'whats the drop rate on wool cloth?'
    assert check('about 20% off Defias Highwayman', record, q) == ''
    assert check('about 30 percent from humanoids', record, q) == 'unsupported_specific'
    assert check("it's guaranteed off Flesh Eater", record, q) == 'unsupported_specific'


def test_rank_book_guard():
    from chatter_evidence import Evidence
    from chatter_factual import check
    record = Evidence('npc_service', 'server_data', 'found', {
        'specialty': 'first aid', 'rank': 'Expert', 'learned_from_item': 'Expert First Aid - Under Wraps',
        'sold_by': [{'name': 'Deneb Walker', 'title': 'Scrolls & Potions'}],
        'trainer_note': 'trainers do not teach this rank'}).render()
    q = 'where do i learn expert first aid?'
    assert check('Shaina Fuller can teach you expert', record, q) == 'contradicts_evidence'
    assert check('any first aid trainer can do it', record, q) == 'contradicts_evidence'
    assert check("trainers don't teach it, it's a book, Deneb Walker sells it", record, q) == ''
    assert check('grab the Expert First Aid - Under Wraps book, Deneb Walker has it', record, q) == ''


def test_prompt_style_cleanup_leaves_data_records_alone():
    from chatter_unslop import unslop_prompt
    data = '{"kind":"npc_service","learned_from_item":"Expert First Aid - Under Wraps"}'
    out = unslop_prompt('say it plain - no dashes\n' + data)
    assert out.split('\n') == ['say it plain, no dashes', data]
