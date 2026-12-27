"""Fixes from the live chat review of 2026-12-26 (release-review/live-chat-review-20261226)."""

from pathlib import Path
import subprocess
import sys

import pytest

TESTS = Path(__file__).resolve().parent
MODULE = TESTS.parents[1]
SRC = MODULE / 'src'
sys.path.insert(0, str(TESTS.parent))
sys.path.insert(0, str(TESTS))
import test_normal_mode_player_chat  # noqa: F401,E402 - optional SDK stubs
from test_chatter2_cpp_policy import build  # noqa: E402
import chatter_proximity as prox  # noqa: E402
import chatter_surfaces as surfaces  # noqa: E402
from chatter_constants import PROXIMITY_CHAT_TOPICS, PROXIMITY_PLAYER_CHAT_TOPICS  # noqa: E402
from chatter_events import build_event_context  # noqa: E402
from chatter_text import cleanup_message, parse_single_response  # noqa: E402


# -- loot ----------------------------------------------------------------------

def test_loot_policy_executes(tmp_path):
    exe, result = build(TESTS / 'cpp' / 'test_loot_policy.cpp', tmp_path)
    if exe is None:
        pytest.skip('no C++ compiler')
    assert result.returncode == 0, result.stdout + result.stderr
    run = subprocess.run([str(exe)], capture_output=True, text=True)
    assert run.returncode == 0, run.stdout


def test_loot_hook_uses_the_gate_for_every_quality():
    text = (SRC / 'LLMChatterGroupCombat.cpp').read_text(encoding='utf-8')
    body = text[text.index('void HandleGroupLootEventImpl('):]
    body = body[:body.index('"bot_group_loot"')]
    assert '_groupLootGate.TryAcquire(' in body
    assert 'if (quality < 4)\n    {' not in body
    assert body.index('IsCurrencyToken()') < body.index('TryAcquire(')


@pytest.mark.parametrize('key,default', [
    ('LLMChatter.GroupChatter.LootEpicCooldown', 20),
    ('LLMChatter.GroupChatter.LootRepeatSeconds', 600),
    ('LLMChatter.HolidayRunningCooldownSeconds', 14400),
])
def test_new_options_are_documented_with_the_code_default(key, default):
    assert f'"{key}", {default})' in (SRC / 'LLMChatterConfig.cpp').read_text(encoding='utf-8')
    for conf in ('mod_llm_chatter.conf.dist', 'presets/mod_ll_chatter_quieter.conf.dist'):
        assert f'\n{key} = {default}\n' in (MODULE / 'conf' / conf).read_text(encoding='utf-8')


# -- holidays ------------------------------------------------------------------

def _holiday(extra):
    return build_event_context({'id': 1, 'event_type': 'holiday_start', 'extra_data': extra})


def test_a_holiday_only_begins_on_its_first_day():
    assert 'has just begun' in _holiday('{"event_name":"Winter Veil","running_minutes":1439}')
    later = _holiday('{"event_name":"Winter Veil","running_minutes":14400}')
    assert 'just begun' not in later
    assert 'Winter Veil event is still running (day 11)' in later
    # Rows queued by an older worldserver carry no age.
    assert 'has just begun' in _holiday('{"event_name":"Winter Veil"}')


# -- leaked format words -------------------------------------------------------

@pytest.mark.parametrize('raw,text,emote', [
    ('thanks, back up now\tJSONObject', 'thanks, back up now', None),
    ('low mana, drinking for a sec. emote absent, "action": null}', 'low mana, drinking for a sec.', None),
    ("Hey, Skazo's in. JSON_FORMAT\U0004e241", "Hey, Skazo's in.", None),
    ('Just joined, ready to keep pace.\tJSONObject?', 'Just joined, ready to keep pace.', None),
    ('Could use fewer puddles.\tJSONObject emote none action null', 'Could use fewer puddles.', None),
    ('Hey, ready to push through this dungeonjson', 'Hey, ready to push through this dungeon', None),
    ('less painful, Floppy.\temote?', 'less painful, Floppy.', None),
    ('on to the next one. emote none', 'on to the next one.', None),
    ("Thanks, I'm back up.\temote:thank", "Thanks, I'm back up.", 'thank'),
    ("let's get moving\tJSONObject emote: \"none", "let's get moving", None),
    ('{"message":"nice drop.\\tJSONObject","emote":"cheer"}', 'nice drop.', 'cheer'),
])
def test_format_words_never_reach_chat(raw, text, emote):
    parsed = parse_single_response(raw)
    assert parsed['message'] == text
    if emote:
        assert parsed['emote'] == emote
    assert cleanup_message(raw.split(', "action"')[0]) == text or raw.startswith('{')


@pytest.mark.parametrize('line', [
    'nice emote',
    'which emote?',
    'lol that emote',
    'jason went afk',
    'love the train emote, never gets old',
    'time for some action',
    'lf healer: none so far',
])
def test_ordinary_lines_keep_their_ending(line):
    assert parse_single_response(line)['message'] == line
    assert cleanup_message(line) == line


# -- low mana ------------------------------------------------------------------

@pytest.fixture
def guards():
    surfaces.configure({'LLMChatter.Surfaces.Enable': '1'})
    yield
    surfaces.configure({'LLMChatter.Surfaces.Enable': '0'})


def test_low_mana_line_is_supported_by_the_low_mana_prompt(guards):
    reply = '{"message":"i\'m low on mana, drinking now.","emote":null}'
    assert surfaces.check_reply(reply, 'You are almost out of mana. Write a very short callout', 'precache') == ''
    assert surfaces.check_reply(reply, 'You just joined a party.', 'precache') == 'invented_self_stat'
    # Another speaker's mana in the chat history licenses nothing.
    assert surfaces.check_reply(reply, 'Bob: im out of mana', 'precache') == 'invented_self_stat'


def test_only_talk_about_the_format_is_dropped(guards):
    assert surfaces.check_reply('thanks, back in it now JSON', 'p', 'reaction_rez') == ''
    assert surfaces.check_reply('gehennas. JSON? Wait format required. Need output only json.',
                                'p', 'reaction_death') == 'meta_leak'


# -- /say topics ---------------------------------------------------------------

def _conversation(monkeypatch, participants):
    monkeypatch.setattr(prox, '_describe_speaker', lambda db, speaker: speaker['name'])
    monkeypatch.setattr(prox, '_query_bot_traits', lambda db, guid: {})
    return str(prox._conversation_prompt(None, {'max_lines': 2}, participants, config={}))


def test_bots_talking_to_bots_get_player_topics_only(monkeypatch):
    bots = [{'name': 'Anna', 'bot_guid': 1}, {'name': 'Bert', 'bot_guid': 2}]
    villager = set(PROXIMITY_CHAT_TOPICS) - set(PROXIMITY_PLAYER_CHAT_TOPICS)
    for _ in range(40):
        text = _conversation(monkeypatch, bots)
        assert 'NPC angle' not in text and '[NPC]' not in text
        seed = text.split('Topic seed: ', 1)[1].split('\\n', 1)[0].split('\n', 1)[0]
        assert seed not in villager


def test_a_real_npc_still_gets_its_own_topic(monkeypatch):
    text = _conversation(monkeypatch, [{'name': 'Anna', 'bot_guid': 1}, {'name': 'Guard', 'is_npc': True}])
    assert 'NPC angle' in text and '[NPC]' in text
