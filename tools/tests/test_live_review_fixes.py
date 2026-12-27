"""Fixes from the live chat review of 2026-12-08 (release-review/live-chat-review-20261208)."""

import json
from pathlib import Path
import sys

import pytest

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent))
sys.path.insert(0, str(TESTS))
import test_normal_mode_player_chat  # noqa: F401,E402 - optional SDK stubs
import chatter_evallog  # noqa: E402
import chatter_request_logger as reqlog  # noqa: E402
from chatter_group import is_addon_announcement  # noqa: E402
from chatter_social import decide_general, decide_party  # noqa: E402


# -- addon lines are not something the player said ------------------------------

ADDON_LINES = [
    '{rt1} Questie: 8/8 Tough Wolf Meat for [Dwarven Outfitters]!',
    "Questie: 1/1 Felix's Box for [A Refugee's Quandary]!",
    '{skull}{rt8} Questie: 6/6 Rockjaw Trogg for [A New Threat]!',
    '{rt1} Questie: 4/4 Chunk of Boar Meat for |cffffff00|Hquest:384:5|h[Beer Basted Boar Ribs]|h|r!',
    '<DBM> Pull in 10 sec',
    'Details!: Damage Done for Hellfire Ramparts',
    'Recount - Damage Done',
    '3/10 Mangy Wolf slain for [Wolves at Our Heels]',
    'Quest accepted: [The Boar Hunter]',
]

PLAYER_LINES = [
    'Hows everyone',
    'got 8/10 wolves, need 2 more',
    'what traps?',
    'ill tank',
    'anyone got water?',
    'dbm says pull in 10 lol',
    'questie is broken for me',
    '5/5 on boars, ready?',
    'quest done, want to turn in?',
    'can someone heal me?',
]


@pytest.mark.parametrize('line', ADDON_LINES)
def test_addon_lines_are_recognised(line):
    assert is_addon_announcement(line)


@pytest.mark.parametrize('line', PLAYER_LINES)
def test_typed_lines_are_not(line):
    assert not is_addon_announcement(line)


def test_party_and_general_stay_silent_on_addon_lines():
    line = ADDON_LINES[0]
    assert decide_party(line, [{'guid': 1, 'name': 'Cooplock'}]).reason == 'addon_message'
    assert decide_general(line).reason == 'addon_message'


# -- the request log never holds a private whisper ---------------------------------

@pytest.fixture
def request_log(tmp_path):
    path = tmp_path / 'llm_requests.jsonl'
    reqlog.init_request_logger({'LLMChatter.RequestLog.Enable': '1', 'LLMChatter.RequestLog.Path': str(path)})
    yield path
    reqlog._enabled = False


def entries(path):
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]


def test_whisper_label_is_redacted(request_log):
    reqlog.log_request('bot_player_whisper', 'Grimblade whispers: ill tank', '{"message": "sounds good"}',
                       'm', 'p', 5, system_prompt='persona')
    [entry] = entries(request_log)
    assert entry['prompt'] == entry['response'] == entry['system_prompt'] == '[redacted whisper]'
    assert 'ill tank' not in request_log.read_text(encoding='utf-8')


def test_call_inside_a_whisper_event_is_redacted(request_log):
    # The bot-action classifier runs with its own label inside the whisper event.
    with chatter_evallog.scope(1, 'bot_player_whisper'):
        reqlog.log_request('bot_action_intent', 'Line: fort me please', '{"intent": "none"}', 'm', 'p', 5)
    [entry] = entries(request_log)
    assert entry['prompt'] == '[redacted whisper]'


def test_public_calls_are_kept(request_log):
    with chatter_evallog.scope(2, 'bot_group_player_msg'):
        reqlog.log_request('group_player_msg', 'Coop said: what traps?', 'the ones by the door', 'm', 'p', 5)
    [entry] = entries(request_log)
    assert entry['prompt'] == 'Coop said: what traps?'


# -- join chatter: a raid filling up does not hear a hello every few seconds ----

import chatter_variety  # noqa: E402
import chatter_group  # noqa: E402
from chatter_db import is_placeholder_item  # noqa: E402


@pytest.fixture
def fresh_budget():
    chatter_variety.reset()
    yield
    chatter_variety.reset()


def test_five_minute_cap_holds_across_minutes(fresh_budget):
    # Live 2026-12-02: ten join lines in under three minutes.
    allowed = [chatter_variety.greeting_slot(19, {}, now=t) for t in range(0, 180, 15)]
    assert sum(allowed) == 4


def test_per_minute_cap_still_applies(fresh_budget):
    config = {'LLMChatter.GroupChatter.GreetingsPerFiveMinutes': '0'}
    allowed = [chatter_variety.greeting_slot(20, config, now=t) for t in (0, 1, 2, 3, 4, 61)]
    assert allowed == [True, True, True, False, False, True]


def test_window_frees_up_after_five_minutes(fresh_budget):
    for t in (0, 1, 2, 70):
        assert chatter_variety.greeting_slot(21, {}, now=t)
    assert not chatter_variety.greeting_slot(21, {}, now=200)
    assert chatter_variety.greeting_slot(21, {}, now=305)


def test_welcome_and_composition_share_the_budget(fresh_budget):
    for _ in range(3):
        assert chatter_group._join_chatter_slot(22, {})
    assert not chatter_group._join_chatter_slot(22, {})
    # JoinBatchGreeters 0 keeps the old unbudgeted behaviour.
    assert chatter_group._join_chatter_slot(22, {'LLMChatter.GroupChatter.JoinBatchGreeters': '0'})


# -- items no player can own never reach Trade chat -------------------------------

@pytest.mark.parametrize('name', ['1500 Test sword 80 purple', 'Test Sword', 'Deprecated Shield',
                                  'zzOLD Leather', '<Unused> Ring', 'Monster Placeholder Axe', ''])
def test_placeholder_items(name):
    assert is_placeholder_item(name)


@pytest.mark.parametrize('name', ['Light-Touched Breastplate', 'Old Crafty', 'Testament of Hope',
                                  'Contest Winner\'s Tabard', 'Adamantite Sharpening Stone', 'Robes of Insight'])
def test_real_items(name):
    assert not is_placeholder_item(name)


# -- a colon in a linked name is not a second speaker ------------------------------

from chatter_shared import replace_placeholders  # noqa: E402
from chatter_text import cleanup_message  # noqa: E402

LINKED = [
    ('oddly lucky drop: {{item:%s}}', 'item', 'Formula: Enchant Weapon, Lesser Beastslayer'),
    ('{{item:%s}} dropped, epic plans!', 'item', 'Plans: Felfury Gauntlets'),
    ('Is {{spell:%s}} worth the gold, or does it bite too hard?', 'spell', 'Shadow Word: Death'),
    ('lfg for {{quest:%s}} in hellfire. Need his head.', 'quest', 'Wanted: Worg Master Kruush'),
    ('for {{quest:%s}}, objectives are around the gateways, right?', 'quest',
     'Mission: The Murketh and Shaadraz Gateways'),
    ('{{quest:%s}} done, that was a long one.', 'quest', 'The Ring of Blood: Rokdar the Sundered Lord'),
]


@pytest.mark.parametrize('template,kind,name', LINKED)
def test_linked_names_with_a_colon_are_not_cut(template, kind, name):
    data = {f'{kind}_data': {f'{kind}_id': 7, f'{kind}_name': name}}
    before, after = (template % name).split('{{%s:%s}}' % (kind, name))
    for text in (cleanup_message(replace_placeholders(template % name, **data)),
                 replace_placeholders(cleanup_message(template % name), **data)):
        assert f'|h[{name}]|h|r' in text
        assert text.startswith(before) and text.endswith(after)
        assert '{' not in text and '}' not in text


@pytest.mark.parametrize('text', [
    'anyone selling a Recipe: Haste Potion today?',
    'the priest forgot Power Word: Fortitude again',
])
def test_plain_text_game_names_are_not_cut(text):
    assert cleanup_message(text) == text


def test_a_real_second_speaker_is_still_cut():
    link = '|cFF1eff00|Hitem:22913:0:0:0:0:0:0:0|h[Recipe: Haste Potion]|h|r'
    assert cleanup_message('Well fought out there! Cylaea: Hold, do you smell that?') == 'Well fought out there!'
    assert cleanup_message(f'nice, {link} dropped. Cylaea: grats!') == f'nice, {link} dropped'
