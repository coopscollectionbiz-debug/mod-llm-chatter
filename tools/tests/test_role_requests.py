"""Role-directed Party requests ("can the healer top me off before the pull?"), offline."""
import json
from pathlib import Path
import sys
import time
from unittest.mock import patch

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
import test_normal_mode_player_chat  # noqa: F401,E402 - optional SDK stubs
import chatter_social as social  # noqa: E402
from chatter_dialogue import role_request_note  # noqa: E402
from chatter_group import _is_playerbot_command  # noqa: E402

HEALER = {'Druidtest': 'healer', 'Worgentest': 'tank'}
NO_HEALER = {'Druidtest': 'melee_dps', 'Worgentest': 'tank'}


def note(message, speaker='Druidtest', klass='Druid', roles=HEALER):
    return role_request_note(message, 'Test', speaker, klass, roles)


def test_unnamed_request_tells_the_healer_it_is_for_them_and_who_needs_it():
    text = note('can the healer top me off before the pull?')
    assert 'You are the healer here, so this request is for you' in text
    assert 'Test is asking you to heal Test' in text
    assert 'Never say you healed, topped off or will heal anyone' in text and 'Do not mention chat' in text


def test_named_healer():
    assert 'asking you to heal Test' in note('druidtest can you top me off before the pull?')


def test_wrong_recipient_knows_it_cannot_heal_and_who_can():
    text = note('worgentest can you top me off before the pull?', 'Worgentest', 'Warrior')
    assert 'As a Warrior you cannot heal' in text and 'the healer is Druidtest' in text
    assert "Do not answer on the healer's behalf" in text


def test_unavailable_healer_is_stated_plainly():
    text = note('can the healer top me off before the pull?', 'Worgentest', 'Warrior', NO_HEALER)
    assert 'None of the bots in this group is the healer' in text
    hybrid = note('can the healer top me off before the pull?', 'Druidtest', 'Druid', NO_HEALER)
    assert 'You are not the healer in this group' in hybrid


def test_heal_for_someone_else_and_resurrection():
    assert 'The heal is for Worgentest' in note('can you heal worgentest pls')
    assert 'asking you to resurrect Test' in note('can someone rez me')


@pytest.mark.parametrize('message', [
    'everyone ready?', 'who is healing this run?', 'healer how is your mana?', 'is the healer oom?',
    'that pull was rough, heals were great', 'resto druid here', 'lol nice', 'who has aggro?',
])
def test_readiness_information_and_ordinary_lines_get_no_note(message):
    assert note(message) == ''


def test_the_note_reaches_the_party_prompt_and_the_right_bot_answers(monkeypatch):
    from chatter_reply import generate_reactive_reply
    import chatter_llm
    bots = [{'bot_guid': 6009, 'bot_name': 'Druidtest', 'role': 'healer', 'last_reply': 0},
            {'bot_guid': 20014, 'bot_name': 'Worgentest', 'role': 'tank', 'last_reply': 0}]
    message = 'can the healer top me off before the pull?'
    decision = social.decide_party(message, bots, player_guid=2004, command_authority=2)
    assert decision.respond and decision.bot['bot_name'] == 'Druidtest'
    seen = {}

    def fake(client, prompt, config, **kw):
        seen['prompt'] = str(prompt)
        return json.dumps({'message': 'mana is fine, give me a sec'})
    monkeypatch.setattr(chatter_llm, 'call_llm', fake)
    live = {'t': time.time() * 1000, '_captured': time.time(), 'anchor': {'m': 0, 'i': 0, 'p': 1},
            'bots': [{'g': 6009, 'a': 1, 'c': 0, 'hp': 100, 'pt': 0, 'pp': 90, 'role': 'healer'}]}
    result = generate_reactive_reply(
        client=None, config={}, speaker={'guid': 6009, 'name': 'Druidtest', 'class': 'Druid', 'race': 'Night Elf',
                                         'level': 60, 'gender': 'male'},
        channel='party', asker='Test', message=message, live=live,
        extra_note=note(message))
    assert 'this request is for you: Test is asking you to heal Test' in seen['prompt']
    assert seen['prompt'].index('this request is for you') < seen['prompt'].index('Test just said:')
    assert result.message


def test_party_handler_passes_live_roles_to_the_note():
    source = (TOOLS / 'chatter_group.py').read_text(encoding='utf-8')
    body = source[source.index('def _reply_party_turn_v2('):source.index('def process_group_player_msg_event(')]
    assert 'role_request_note(player_message, player_name, bot_name' in body
    assert 'extra_note=role_note' in body


# -- the "help" collision: Playerbots command versus Chatter's combat response -----------------

def test_help_prefix_is_a_playerbots_command_for_the_master_only():
    assert _is_playerbot_command('help', 2) and _is_playerbot_command('help', 0)
    assert _is_playerbot_command('help adds on me!', 2)          # the master's bots run HelpAction
    assert not _is_playerbot_command('help adds on me!', 0)      # prose from someone the bots ignore


def test_bare_combat_callout_stays_with_playerbots_ai():
    bots = [{'bot_guid': 6009, 'bot_name': 'Druidtest', 'role': 'healer', 'last_reply': 0},
            {'bot_guid': 20014, 'bot_name': 'Worgentest', 'role': 'tank', 'last_reply': 0}]
    # No name, role word or question: Chatter adds no promise the game cannot keep.
    assert social.decide_party('adds on me!', bots, player_guid=2004, command_authority=2).reason == \
        'not_addressed_to_bots'
    addressed = social.decide_party('worgentest adds on me!', bots, player_guid=2004, command_authority=2)
    assert addressed.respond and addressed.bot['bot_name'] == 'Worgentest'


# Staging role session H1 (follow-up pass): "adds on me!" inside an active thread
# reached Druidtest, the healer, who answered "On them, peeling now."
@pytest.mark.parametrize('message', ['adds on me!', 'worgentest adds on me!', 'can you grab the adds?',
                                     'peel for me pls', 'boss off me!'])
def test_combat_callout_note_forbids_claimed_actions(message):
    text = note(message)
    assert 'calling out trouble in a fight' in text
    assert 'never say you are attacking, peeling, taunting, grabbing, healing or on it' in text
    assert 'Do not mention chat' in text


@pytest.mark.parametrize('reply', [
    'On them, peeling now.', 'on it', 'Taunting now', 'grabbing them', "I'll peel", 'got aggro',
    'healing you now', 'coming to you', "i'll grab the adds", 'peeled them off you',
])
def test_combat_action_claims_are_refused(reply):
    from chatter_factual import _check_ability
    assert _check_ability(reply, 'adds on me!', []) == 'unsupported_ability'


@pytest.mark.parametrize('reply', [
    'Careful, more coming from the left.', 'Pop a defensive.', 'yikes', 'Watch your health.',
    'Back up into the doorway so they stack.',
])
def test_combat_warnings_and_tips_survive(reply):
    from chatter_factual import _check_ability
    assert _check_ability(reply, 'adds on me!', []) in ('', None)


def test_combat_claims_outside_a_callout_are_not_this_guard():
    from chatter_factual import _check_ability
    assert _check_ability('I was on it all night', 'how was the raid?', []) in ('', None)
