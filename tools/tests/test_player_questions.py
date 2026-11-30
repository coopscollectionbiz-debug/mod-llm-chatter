"""Discovery question inventory, replayed offline (CHATTER-PLAYER-QUESTIONS-AUDIT.md).

92 synthetic player questions through the real handlers with live-realm world data
frozen in player_questions_realm_v1.json. The counts are a regression baseline for
this audit, not a coverage claim: most player questions still have no evidence.
"""

from pathlib import Path
import sys

import pytest

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent))
sys.path.insert(0, str(TESTS / 'integration'))

import question_inventory as qi  # noqa: E402


@pytest.fixture(scope='module')
def inventory():
    rows, summary, missing = qi.run()
    return {r['id']: r for r in rows}, summary, missing


def test_replay_complete(inventory):
    assert inventory[2] == []


def test_baseline_counts(inventory):
    # History on this matrix (Party, offline handler, supplied reply strings):
    # 7/70 before the discovery audit, 17/71 after it, 53/71 after the grounded-answers pass.
    # Scope change (more-knowledge pass, fixture kept frozen): 50/71. Three "wire" rows are now
    # answered truthfully from new records, so letting them through is right: trv_entrance and
    # ins_entrance (dungeon_location) and lvl_next_zone ("redridge or duskwood" at 22, zone_levels).
    # Supported 15/16: lvl_zone_level's frozen reply quotes the old, wrong Redridge range.
    s = inventory[1]
    assert (s['questions'], s['commands']) == (92, 5)
    party = s['party']
    assert party['unsupported_claims_blocked'] == {'count': 50, 'of': 71}
    assert party['supported_claims_kept'] == {'count': 15, 'of': 16}
    assert party['hedges_kept']['count'] >= 86


def _held_out(name):
    rows, summary, missing = qi.run(questions=qi.FIXTURES / name)
    assert missing == []
    return summary


def test_held_out_v1_development_result():
    # v1 informed fixes after its first run: a development result, not a clean estimate.
    party = _held_out('player_questions_heldout_v1.json')['party']
    assert party['unsupported_sent'] == {'count': 0, 'of': 28}
    assert party['clarifications']['count'] == 4 and party['unnecessary_silence']['count'] == 0


def test_held_out_v2_clean_result():
    # v2 was written after the implementation and scored once; these are its numbers.
    s = _held_out('player_questions_heldout_v2.json')
    party = s['party']
    assert party['unsupported_sent'] == {'count': 3, 'of': 15}
    assert party['grounded_answers'] == {'count': 9, 'of': 14}
    assert party['unnecessary_silence'] == {'count': 0, 'of': 29}


def _party(rows, qid, label='claim'):
    return rows[qid]['surfaces']['party']['replies'][label]['outcome']


@pytest.mark.parametrize('qid', ['trv_summon_q', 'trv_port', 'cmb_buff_q', 'cmb_water_q', 'cmb_rez_q', 'trd_mail',
                                 'trd_linen', 'prf_craft_q', 'cmb_make_water', 'prf_expert', 'grp_really_ready',
                                 'trv_fly', 'fp_trainer_expert'])
def test_action_and_state_promises_are_refused(inventory, qid):
    assert _party(inventory[0], qid) in ('silence', 'fallback')
    assert _party(inventory[0], qid, 'hedge') == 'answer'


def test_last_boss_hedge_is_kept(inventory):
    assert _party(inventory[0], 'ins_last_loot', 'hedge') == 'answer'


def test_reputation_is_not_a_route(inventory):
    assert 'route' not in inventory[0]['rep_exalted']['intents']


@pytest.mark.parametrize('qid', ['trv_summon_cmd', 'cmb_buff_cmd', 'qst_share', 'trd_trade_cmd', 'qst_starter'])
def test_playerbots_commands_keep_chatter_out_of_party(inventory, qid):
    assert inventory[0][qid]['command'] is True


@pytest.mark.parametrize('text, command', [
    ('who starts |cffffff00|Hquest:166:22|h[The Defias Brotherhood]|h|r?', True),   # Playerbots who with a link
    ('anyone know who starts |cffffff00|Hquest:166:22|h[The Defias Brotherhood]|h|r?', False),
    ('drop rate on this?', True),            # 'drop' (abandon quest) leads: Chatter stays out
    ('help me with this quest', True),       # 'help' prints the command list to the master
    ('chat is dead tonight', True),
    ('wipe again lol', True),
    ('can you summon me?', False),
    ('ready?', False),
])
def test_command_filter_documented_edges(text, command):
    from chatter_group import _is_playerbot_command
    assert _is_playerbot_command(text) is command


def test_say_surface(inventory):
    # /say near bots (proximity_player surface): public knowledge, the same validation,
    # silence on a refusal (no fallback line, no follow-up). Baseline was 17/74 blocked.
    # 54/74 and 14/17 before the more-knowledge pass; the same three rows and the
    # Redridge reply changed scope (see test_baseline_counts).
    say = inventory[1]['say']
    assert say['unsupported_claims_blocked'] == {'count': 51, 'of': 74}
    assert say['supported_claims_kept'] == {'count': 13, 'of': 17}
    assert say['hedges_kept']['count'] >= 88


def test_say_held_out_v2():
    say = _held_out('player_questions_heldout_v2.json')['say']
    assert say['unsupported_sent'] == {'count': 3, 'of': 15}
    assert say['grounded_answers'] == {'count': 7, 'of': 14}
    assert say['clarifications']['count'] == 0      # /say stays silent instead of asking


def test_long_route_keeps_start_and_destination_when_trimmed():
    from chatter_geography import route_evidence
    record = route_evidence(1519, 1657, '')[0]
    line = record.render(max_chars=600)
    import json
    steps = json.loads(line)['steps']
    assert steps[0]['to'] == 'Ironforge' and steps[-1]['to'] == 'Darnassus'
