"""Turn-taking, audience and gpt-6-luna output fixes from the 2026-11-28 replay (no network).

Each case is a frozen dev-window failure: who should speak, whether anyone
should, and what may reach chat.
"""

from datetime import datetime, timedelta
from pathlib import Path
import sys

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))

import chatter_social  # noqa: E402
from chatter_text import parse_single_response  # noqa: E402
from chatter_guild_player import _question_topology, guild_turn_gate  # noqa: E402

T0 = datetime(2026, 11, 28, 20, 0, 0)
BOTS = [{'bot_guid': 900001, 'bot_name': 'Aldric', 'role': 'healer'},
        {'bot_guid': 900002, 'bot_name': 'Brakka', 'role': 'tank'},
        {'bot_guid': 900003, 'bot_name': 'Selwyn', 'role': 'dps'}]


def row(name, guid, text, t, bot=False):
    return {'speaker_name': name, 'speaker_guid': guid, 'is_bot': bot, 'message': text,
            'created_at': T0 + timedelta(seconds=t)}


# -- Party: the bot whose thread it is answers ------------------------------

def test_party_follow_up_goes_to_the_thread_holder():
    history = [row('Tamsin', 800001, 'selwyn are you doing tailoring?', -30),
               row('Selwyn', 900003, 'yeah, just hit 120', -24, bot=True),
               row('Tamsin', 800001, 'nice, do you need linen?', 0)]
    decision = chatter_social.decide_party('nice, do you need linen?', BOTS, [], history, 800001)
    assert decision.respond and decision.bot['bot_name'] == 'Selwyn' and decision.reason == 'continues_thread'


def test_party_role_question_still_goes_by_role():
    history = [row('Selwyn', 900003, 'that pack was rough', -10, bot=True),
               row('Tamsin', 800001, 'heals ready?', 0)]
    decision = chatter_social.decide_party('heals ready?', BOTS, [], history, 800001)
    assert decision.respond and decision.bot['bot_name'] == 'Aldric'


def test_party_unrelated_question_without_thread_uses_scoring():
    history = [row('Tamsin', 800001, 'do we clear the house first?', 0)]
    decision = chatter_social.decide_party('do we clear the house first?', BOTS, [], history, 800001)
    assert decision.respond and decision.reason != 'continues_thread'


# -- General: statements between two humans are theirs -----------------------

def test_general_statement_answering_another_human_stays_quiet():
    history = [row('Jessa', 800003, 'LFG deadmines, need a healer', -25),
               row('Orvek', 800002, 'inv me, resto shaman', -18),
               row('Jessa', 800003, 'sent', 0)]
    decision = chatter_social.decide_general('sent', history, 800003)
    assert not decision.respond and decision.reason == 'human_exchange'


def test_general_question_after_a_human_line_is_still_answered():
    history = [row('Orvek', 800002, 'anyone selling linen?', -20),
               row('Jessa', 800003, 'is the lighthouse worth a visit?', 0)]
    assert chatter_social.decide_general('is the lighthouse worth a visit?', history, 800003).respond


def test_general_old_human_line_is_not_an_exchange():
    history = [row('Orvek', 800002, 'inv me', -900), row('Jessa', 800003, 'heading out now', 0)]
    assert chatter_social.decide_general('heading out now', history, 800003).respond


# -- Guild: lines aimed at humans, and human exchanges -----------------------

GUILD_RECENT = [{'speaker_name': 'Orvek', 'is_bot': False, 'message': 'anyone up for SM later?'},
                {'speaker_name': 'Tamsin', 'is_bot': False, 'message': 'me, around 8'}]


def test_guild_line_opening_with_a_human_name_is_for_that_human():
    recent = GUILD_RECENT + [{'speaker_name': 'Orvek', 'is_bot': False, 'message': 'tamsin bring your alt too'}]
    assert guild_turn_gate('tamsin bring your alt too', 'Orvek', recent, ['Ilsa', 'Torvald', 'Wren']) == \
        'addressed_to_human'
    assert guild_turn_gate('@Tamsin you coming?', 'Orvek', recent, ['Ilsa']) == 'addressed_to_human'


def test_guild_grats_after_another_human_is_their_exchange():
    recent = [{'speaker_name': 'Tamsin', 'is_bot': False, 'message': 'orvek did you finally get the mount?'},
              {'speaker_name': 'Orvek', 'is_bot': False, 'message': 'yep, 100g later lol'},
              {'speaker_name': 'Tamsin', 'is_bot': False, 'message': 'grats!'}]
    assert guild_turn_gate('grats!', 'Tamsin', recent, ['Ilsa', 'Wren']) == 'human_exchange'


def test_guild_lines_for_bots_or_the_group_pass():
    recent = GUILD_RECENT + [{'speaker_name': 'Orvek', 'is_bot': False, 'message': 'wren you coming too?'}]
    assert guild_turn_gate('wren you coming too?', 'Orvek', recent, ['Wren']) == ''
    recent = [{'speaker_name': 'Jessa', 'is_bot': False, 'message': 'anyone know a wool spot?'}]
    assert guild_turn_gate('anyone know a wool spot?', 'Jessa', recent, ['Wren']) == ''
    # A question after another human's line is still open to the guild.
    recent = GUILD_RECENT + [{'speaker_name': 'Orvek', 'is_bot': False, 'message': 'what time works for everyone?'}]
    assert guild_turn_gate('what time works for everyone?', 'Orvek', recent, ['Wren']) == ''


def test_guild_question_gets_an_answer_not_a_conversation():
    assert _question_topology('anyone know a wool spot?', 'conversation', 3) == ('single', 1)
    assert _question_topology('anyone know a wool spot?', 'multi_reply', 2) == ('multi_reply', 2)
    assert _question_topology('evening all', 'conversation', 3) == ('conversation', 3)


def test_guild_gate_runs_before_the_addressee_model_call():
    source = (TOOLS / 'chatter_guild_player.py').read_text(encoding='utf-8')
    start = source.index('def process_guild_player_message_event')
    body = source[start:]
    assert body.index('guild_turn_gate(') < body.index('find_addressed_bot(')


# -- gpt-6-luna output shapes never reach chat as JSON ------------------------

def test_plain_text_with_trailing_side_fields():
    parsed = parse_single_response('Tamsin down. Pillager hits hard. {"emote":"sad","action":null}')
    assert parsed == {'message': 'Tamsin down. Pillager hits hard.', 'emote': 'sad', 'action': None}


def test_brace_stripped_side_fields():
    assert parse_single_response('pillager on me, help!"emote":"helpme","action":null')['message'] == \
        'pillager on me, help!'


def test_quoted_line_with_bare_field_lines():
    raw = '"That woodcarver hits harder than it looks."\n"none"\n"action": null'
    assert parse_single_response(raw)['message'] == 'That woodcarver hits harder than it looks.'


def test_multi_line_text_is_kept_and_json_still_parses():
    assert parse_single_response('line one\nline two') ['message'] == 'line one\nline two'
    assert parse_single_response('{"message": "need mana", "emote": null, "action": null}')['message'] == 'need mana'
    assert parse_single_response('{"emote":"wave"}')['message'] == ''


def test_meta_leak_is_discarded():
    import chatter_surfaces
    chatter_surfaces.configure({})
    assert chatter_surfaces.check_reply('Sneed got you. JSON? Wait output must JSON only.', 'p',
                                        'reaction_death') == 'meta_leak'
    assert chatter_surfaces.check_reply('{"message": "rip", "emote": null}', 'p', 'reaction_death') == ''


# -- Voice: death reactions and conversation openings -------------------------

def test_death_prompt_does_not_force_naming_or_questions():
    import chatter_group_prompts as g
    reactor = {'guid': 900001, 'name': 'Aldric', 'class': 'Priest', 'race': 'Human', 'level': 30, 'gender': 'male'}
    text = str(g.build_death_reaction_prompt(reactor, ['dry', 'steady', 'blunt'], 'Tamsin', 'Defias Pillager',
                                             'normal', is_player_death=True))
    assert 'Mention Tamsin by name' not in text and 'Naming Tamsin is optional' in text
    assert 'Do not ask a question' in text and 'party leader' not in text
    assert "'rip'" not in text and 'practical note' not in text  # quoted examples were copied on the A/B


def test_social_rule_discourages_agreement_openers():
    import chatter_surfaces
    assert 'do not open a reply by agreeing' in chatter_surfaces._SOCIAL
