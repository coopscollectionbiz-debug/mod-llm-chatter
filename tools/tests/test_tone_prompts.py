"""Prompt causes of unearned positivity (2026-11-28 personality addendum); offline.

Production lines (gpt-4o-mini, 11.8k) praised 91% of loot and cheered or
thanked by reflex on rezzes, farewells and greetings. The templates scripted
the feeling; the shared normal-mode contract already says not to.
"""

from pathlib import Path
import random
import sys
import tempfile

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))

import chatter_personality  # noqa: E402
import chatter_surfaces  # noqa: E402
import chatter_group_prompts as g  # noqa: E402
from chatter_constants import CREATIVE_TWISTS  # noqa: E402

BOT = {'guid': 910023, 'name': 'Orm', 'class': 'Rogue', 'race': 'Dwarf', 'level': 31, 'gender': 'male'}
TR = ['steady', 'plainspoken', 'dry']


@pytest.fixture(autouse=True)
def store(tmp_path):
    chatter_personality.configure({'LLMChatter.Personality.Path': str(tmp_path / 'p.sqlite3')},
                                  lookup=lambda name: {'orm': 910023, 'tamsin': 800001}.get(name.casefold(), 999))
    chatter_surfaces.configure({})
    random.seed(1)
    yield
    chatter_personality._store = None


def text(prompt, label):
    prompt = chatter_surfaces.apply(prompt, label, {})
    return prompt.user_prompt + '\n' + prompt.system_prompt


SCRIPTED = ('nice drop', 'worth mentioning', 'huge find', 'nice find!', 'big fight.', 'express gratitude',
            'leveling up is always exciting', 'celebrate the xp', 'celebrate with your teammates',
            'be proud!', 'be excited for them', 'worth celebrating', 'welcome them briefly')


@pytest.mark.parametrize('label,build', [
    ('reaction_loot', lambda: g.build_loot_reaction_prompt(BOT, TR, 'Cruel Barb', 3, 'normal', looter_name='Tamsin')),
    ('reaction_loot', lambda: g.build_loot_reaction_prompt(BOT, TR, 'Feline Mantle', 2, 'normal', looter_name='Tamsin')),
    ('reaction_loot', lambda: g.build_loot_reaction_prompt(BOT, TR, 'Thunderfury', 5, 'normal', looter_name='Tamsin')),
    ('reaction_kill', lambda: g.build_kill_reaction_prompt(BOT, TR, 'Edwin VanCleef', True, False, 'normal')),
    ('reaction_kill', lambda: g.build_kill_reaction_prompt(BOT, TR, 'Rare Wolf', False, True, 'normal')),
    ('reaction_rez', lambda: g.build_resurrect_reaction_prompt(BOT, TR, 'normal')),
    ('reaction_levelup', lambda: g.build_levelup_reaction_prompt(BOT, TR, 'Tamsin', 30, False, 'normal')),
    ('reaction_quest_complete', lambda: g.build_quest_complete_reaction_prompt(BOT, TR, 'Tamsin', 'Bandanas', 'normal',
                                                                               turnin_npc='Gryan')),
    ('reaction_achievement', lambda: g.build_achievement_reaction_prompt(BOT, TR, 'Tamsin', 'Explore Westfall', False,
                                                                         'normal')),
    ('group_welcome', lambda: g.build_bot_welcome_prompt(BOT, TR, 'Bramwell', 'normal')),
])
def test_event_templates_state_facts_not_feelings(label, build):
    prompt = text(build(), label).casefold()
    for phrase in SCRIPTED:
        assert phrase not in prompt, (label, phrase)
    assert 'match the size of the moment' in prompt  # shared event-surface rule


def test_moment_rule_covers_the_busy_event_surfaces():
    for label in ('reaction_loot', 'reaction_rez', 'reaction_levelup', 'reaction_kill', 'reaction_wipe',
                  'group_welcome', 'group_greeting', 'group_farewell', 'reaction_quest_complete', 'reaction_raid',
                  'general_loot', 'reaction_bg_score'):
        policy = chatter_surfaces.surface_for(label)
        assert 'Match the size of the moment' in policy.rules, label


def test_combat_callouts_and_replies_keep_their_own_rules():
    assert 'Match the size of the moment' not in chatter_surfaces.surface_for('reaction_low_health').rules
    assert 'Match the size of the moment' not in chatter_surfaces.surface_for('reactive_reply').rules


def test_upbeat_creative_twists_are_gone():
    for twist in ('Agree with something nobody said', 'Give unsolicited advice', 'Find an absurd silver lining'):
        assert twist not in CREATIVE_TWISTS


def test_confirmation_requests_are_not_invitations_to_agree():
    from chatter_dialogue import CONFIRMATION, build_reply_prompt
    for text in ('linen cloth drops from wolves and boars right?', "vancleef is the first boss isn't he?",
                 'that is correct?'):
        assert CONFIRMATION.search(text), text
    for text in ('pull after i drink?', 'heals ready?', 'alright?', 'where is the vendor?'):
        assert not CONFIRMATION.search(text), text
    speaker = {'guid': 910023, 'name': 'Orm', 'class': 'Rogue', 'race': 'Dwarf', 'level': 31, 'gender': 'male'}
    prompt, _ = build_reply_prompt(speaker=speaker, profile_line='', profile={}, channel='party', audience_note='',
                                   asker='Tamsin', message='linen drops from wolves right?')
    assert 'Do not agree just to be agreeable' in str(prompt.user_prompt)
    prompt, _ = build_reply_prompt(speaker=speaker, profile_line='', profile={}, channel='party', audience_note='',
                                   asker='Tamsin', message='pull after i drink?')
    assert 'Do not agree just to be agreeable' not in str(prompt.user_prompt)


def test_voice_line_covers_others_wins_and_agreement():
    from chatter_dialogue import voice_line
    terse = voice_line({'friendliness': 20, 'agreeableness': 30, 'patience': 50, 'sarcasm': 30})
    assert 'rarely compliments anyone' in terse and 'says so when it disagrees' in terse
    warm = voice_line({'friendliness': 80, 'agreeableness': 70})
    assert 'warm when something earns it' in warm
