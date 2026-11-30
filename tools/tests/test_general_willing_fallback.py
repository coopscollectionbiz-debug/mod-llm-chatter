"""General: an unaddressed question picked a bot that passes -> another willing bot answers.

Gate 4 staging trace: 'speaker_not_willing' left about 1 in 4 General
questions unanswered although other bots were in the zone.
"""

from contextlib import ExitStack
import json
from pathlib import Path
import sys
from unittest.mock import patch

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent))
sys.path.insert(0, str(TESTS))

import test_normal_mode_player_chat  # noqa: F401,E402 - optional SDK stubs
import chatter_general as general  # noqa: E402


def event(message):
    return {'id': 301, 'subject_guid': 11, 'map_id': 0, 'extra_data': json.dumps({
        'player_name': 'Nell', 'player_message': message, 'bot_guids': [21, 22, 23],
        'bot_names': ['Flint', 'Ash', 'Bram'], 'zone_id': 12,
        'reactive_audience': 'general:1:0:0:12:General - Elwynn Forest', 'reactive_turn': '1:301'})}


PRIMARY = dict(bot1_guid=21, bot1_idx=0, bot1_name='Flint', bot1_race='Human', bot1_class='Mage',
               bot1_class_id=8, bot1_level=24, bot1_gender='male', bot1_traits=[], is_conversation=False,
               brief_casual=False, reply_optional=False)


def run(message, willing):
    with ExitStack() as stack:
        for name, value in {
            '_filter_player_general_candidates': ([21, 22, 23], ['Flint', 'Ash', 'Bram']),
            'recent_transcript': [], '_select_primary_bot': dict(PRIMARY),
            'resolve_and_format_links': (message, ''), 'call_llm': '{"message":"at the bridge"}',
        }.items():
            stack.enter_context(patch.object(general, name, return_value=value))
        stack.enter_context(patch.object(general, '_get_bot_info', side_effect=lambda db, guid: {
            'race': 1, 'name': {21: 'Flint', 22: 'Ash', 23: 'Bram'}.get(guid, 'Nell'), 'class': 8, 'level': 24,
            'gender': 0}))
        stack.enter_context(patch.object(general, 'willing_to_speak',
                                         side_effect=lambda name, guid, mode, directly_addressed=False: willing(name)))
        stack.enter_context(patch.object(general, 'mark_event'))
        queue = stack.enter_context(patch.object(general, 'insert_chat_message'))
        skips = stack.enter_context(patch.object(general, '_skip_general', return_value=False))
        general.process_general_player_msg_event(event(message), None, None, {'LLMChatter.TalentInjectionChance': 0})
    return queue, skips


def test_unaddressed_question_falls_through_to_a_willing_bot():
    queue, skips = run('anyone know where the bank is?', lambda name: name != 'Flint')
    queue.assert_called_once()
    assert queue.call_args.args[1] in (22, 23) and queue.call_args.args[2] in ('Ash', 'Bram')
    skips.assert_not_called()


def test_named_bot_keeps_its_right_to_stay_quiet():
    queue, skips = run('Flint, where is the bank?', lambda name: name != 'Flint')
    queue.assert_not_called()
    assert skips.call_args.args[2] == 'speaker_not_willing'


def test_nobody_willing_is_a_counted_skip():
    queue, skips = run('anyone know where the bank is?', lambda name: False)
    queue.assert_not_called()
    assert skips.call_args.args[2] == 'speaker_not_willing'
