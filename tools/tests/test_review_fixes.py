"""Fixes from the Nov 7-27 production chat review (synthetic inputs only)."""

from pathlib import Path
import sys
from unittest.mock import MagicMock

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))

import chatter_variety as variety  # noqa: E402

BOT = {'name': 'Brannoc', 'class': 'Warrior', 'race': 'Dwarf', 'level': 30, 'guid': 9001}


@pytest.fixture(autouse=True)
def fresh_variety():
    variety.reset()
    yield
    variety.reset()


# -- greetings / welcomes / farewells ------------------------------------------

@pytest.mark.parametrize('kind,line', [
    ('greeting', "Let's just get this done."),
    ('greeting', "let's get this over with"),
    ('farewell', 'gg all, catch ya later'),
    ('farewell', 'Catch you all later, good luck out there!'),
    ('welcome', 'Looks like we got some fresh faces.'),
])
def test_stock_lines_are_flagged(kind, line):
    assert variety.stale_reason(kind, line) == 'stock'


def test_repeats_and_shared_openers_are_flagged():
    variety.note('greeting', 'hey, what are we killing')
    assert variety.stale_reason('greeting', 'Hey, what are we killing!') == 'repeat'
    # gpt-6-luna's stock greeting (5/9 raid lines on the replay) is stock outright.
    assert variety.stale_reason('greeting', 'Hey Tamsin, ready when you are.') == 'stock'
    variety.note('greeting', 'ok fine, lead the way')
    variety.note('greeting', 'ok fine, but i pick the mobs')
    assert variety.stale_reason('greeting', 'ok fine, whatever works') == 'same_opener'
    assert variety.stale_reason('greeting', 'yo. need anything first?') == ''
    assert variety.stale_reason('greeting', 'ok') == ''  # too short to call an opener


def test_with_variety_regenerates_once_and_keeps_fresh_lines():
    calls = []

    def regenerate(extra):
        calls.append(extra)
        return 'alright, point me at something'
    out = variety.with_variety('greeting', "let's just get this done", regenerate)
    assert out == 'alright, point me at something' and len(calls) == 1
    assert "let's just get this done" in calls[0]
    assert variety.with_variety('greeting', 'yo, need water first?', regenerate) == 'yo, need water first?'
    assert len(calls) == 1  # fresh lines cost nothing extra


def test_exact_repeat_after_retry_becomes_silence():
    variety.note('farewell', 'heading off, later')
    assert variety.with_variety('farewell', 'heading off, later', lambda _: 'Heading off, later.') == ''
    # A failed retry keeps a merely stock line rather than going silent.
    assert variety.with_variety('farewell', 'gg all, catch ya later', lambda _: '') == 'gg all, catch ya later'


def test_prompt_note_lists_recent_lines_without_quoting_examples():
    variety.note('greeting', 'sup, ready')
    note = variety.prompt_note('greeting')
    assert 'sup ready' in note and "let's" in note.casefold()


def test_greeting_and_welcome_prompts_drop_the_copied_examples():
    from chatter_group_prompts import (build_batch_welcome_prompt, build_bot_greeting_prompt,
                                       build_bot_welcome_prompt)
    prompts = [
        build_bot_greeting_prompt(BOT, ['blunt', 'wary'], 'normal', player_name='Tomas', group_size=3),
        build_bot_welcome_prompt(BOT, ['blunt', 'wary'], 'Ilse', 'normal'),
        build_batch_welcome_prompt(BOT, ['blunt', 'wary'], ['Ilse', 'Rook'], 'normal'),
    ]
    for prompt in prompts:
        text = str(getattr(prompt, 'user_prompt', prompt)) + str(getattr(prompt, 'system_prompt', ''))
        assert "Sure, let's get this over with" not in text
        assert 'Welcome aboard' not in text and "gang's all here" not in text
        assert 'Use your own words' in text


def test_farewell_prompt_and_retry(monkeypatch):
    import chatter_group_state as state
    variety.note('farewell', 'off to bed, later all')
    responses = iter(['off to bed, later all', 'done for tonight, take care'])
    prompts = []

    def fake_call(client, prompt, config, **kwargs):
        prompts.append(str(prompt))
        return next(responses)
    monkeypatch.setattr(state, 'call_llm', fake_call)
    db = MagicMock()
    db.cursor.return_value.fetchone.return_value = None
    state._generate_farewell(db, None, {'LLMChatter.ChatterMode': 'normal'}, 'Brannoc', 'Dwarf', 'Warrior',
                             'male', ['blunt'], 'normal', 1, 9001)
    assert prompts and 'Use your own words' in prompts[0]
    assert len(prompts) == 2  # the repeat was regenerated once


# -- prompt text bugs -----------------------------------------------------------

def test_voice_line_has_no_doubled_punctuation_word():
    from chatter_dialogue import voice_line
    assert 'punctuation punctuation' not in voice_line({'punctuation': 'ordinary punctuation'})
    assert 'minimal punctuation' in voice_line({'punctuation': 'minimal'})


def test_normal_mode_traits_never_repeat():
    from chatter_mode import resolve_player_personality
    for guid in range(1, 400):
        traits, _ = resolve_player_personality(f'Bot{guid}', guid=guid)
        assert len(traits) == len(set(traits)), traits


# -- precache ---------------------------------------------------------------------

def test_precache_duplicate_detection_and_cooldown():
    import chatter_cache as cache
    db = MagicMock()
    db.cursor.return_value.fetchall.return_value = [("I'm losing {target}!",), ('feel the power of {spell}',)]
    assert cache._is_duplicate_cached(db, 1, 'state_aggro_loss', "im losing {target}")
    assert not cache._is_duplicate_cached(db, 1, 'state_aggro_loss', '{target} is on me now')
    cache._dup_cooldown.clear()
    cache._dup_cooldown[(1, 7, 'combat_pull')] = 100.0
    assert cache._in_dup_cooldown(1, 7, 'combat_pull', now=200.0)
    assert not cache._in_dup_cooldown(1, 7, 'combat_pull', now=100.0 + cache._DUP_COOLDOWN_SECONDS)
    assert not cache._in_dup_cooldown(1, 8, 'combat_pull', now=200.0)


def test_precache_anti_repetition_is_group_wide():
    import chatter_cache as cache
    db = MagicMock()
    cursor = db.cursor.return_value
    cursor.fetchall.return_value = [('a',), ('b',)]
    assert cache._get_recent_cached(db, 4, 7, 'combat_pull') == ['a', 'b']
    sql, params = cursor.execute.call_args[0]
    assert 'bot_guid = %s' not in sql.split('ORDER BY')[0]  # not filtered to this bot
    assert 'LIMIT 8' in sql and params == (4, 'combat_pull', 7)


# -- production bridge-journal bugs (Nov 20-27) ------------------------------------

def test_world_event_prompt_accepts_bot_name_rows():
    """64 KeyError: 'name' tracebacks: weather/day-night/holiday/transport events never spoke."""
    from chatter_prompts import build_event_statement_prompt
    row = {'bot1_name': 'Brannoc', 'bot1_guid': 9001, 'bot1_race': 'Dwarf', 'bot1_class': 'Warrior',
           'bot1_level': 30}
    prompt = build_event_statement_prompt(row, 'Rain starts falling over Dun Morogh.', 'weather_change',
                                          zone_name='Dun Morogh', config={'LLMChatter.ChatterMode': 'normal'})
    text = str(getattr(prompt, 'user_prompt', prompt))
    assert 'Brannoc' in text


def test_normal_mode_tone_fits_its_column_and_three_traits_remain():
    """14 DataError 'Data too long for column tone' failures: those bots got no traits."""
    from chatter_mode import TONE_COLUMN_CHARS, resolve_player_personality
    for guid in range(1, 3000):
        traits, tone = resolve_player_personality(f'Bot{guid}', guid=guid)
        assert len(tone) <= TONE_COLUMN_CHARS and len(traits) == 3 and len(set(traits)) == 3


def test_precache_state_callouts_forbid_numbers():
    """65 precache replies were discarded as invented_self_stat (paid, never used)."""
    from chatter_group_prompts import build_precache_state_prompt
    for state in ('low_health', 'oom'):
        prompt = build_precache_state_prompt(state, 'Brannoc', 'Dwarf', 'Priest', 30, ['blunt'], None, None,
                                             role='healer', recent_cached=[], mode='normal')
        assert 'No numbers or percentages' in str(getattr(prompt, 'user_prompt', prompt))


def test_dungeon_boss_query_orders_outside_the_union():
    """8 'Table ct ... cannot be used in global ORDER clause' failures on MySQL 8."""
    import chatter_shared as shared
    db = MagicMock()
    cursor = db.cursor.return_value
    cursor.fetchall.return_value = [{'name': 'Edwin VanCleef'}]
    shared._dungeon_boss_cache.pop(36, None)
    assert shared.get_dungeon_bosses(db, 36) == ['Edwin VanCleef']
    sql = cursor.execute.call_args[0][0]
    assert 'ORDER BY ct.name' not in sql and ') AS bosses' in sql and sql.rstrip().endswith('ORDER BY name')
    shared._dungeon_boss_cache.pop(36, None)


# -- crowd limits: replies still happen, the crowd does not -------------------------

def test_greeting_limit_lets_a_few_greet_then_goes_quiet_then_recovers():
    cfg = {'LLMChatter.GroupChatter.GreetingsPerMinute': '3'}
    assert [variety.greeting_slot(5, cfg, now=t) for t in (0, 1, 2, 3, 4)] == [True, True, True, False, False]
    assert variety.greeting_slot(6, cfg, now=4)          # another group is unaffected
    assert variety.greeting_slot(5, cfg, now=61)         # window passed: a later joiner greets
    assert all(variety.greeting_slot(7, {'LLMChatter.GroupChatter.GreetingsPerMinute': '0'}, now=t)
               for t in range(20))                       # 0 disables the limit


def test_callout_limit_keeps_two_calls_per_group_window():
    cfg = {}
    assert [variety.callout_slot(9, cfg, now=t) for t in (0.0, 0.5, 1.0, 2.0)] == [True, True, False, False]
    assert variety.callout_slot(10, cfg, now=1.0)
    assert variety.callout_slot(9, cfg, now=10.5)


def test_low_health_handler_skips_the_third_callout_without_a_model_call(monkeypatch):
    import chatter_group_handlers as handlers
    calls, marks = [], []
    monkeypatch.setattr(handlers, 'run_group_handler', lambda *a, **k: calls.append(k['label']) or True)
    monkeypatch.setattr(handlers, '_mark_event', lambda db, event_id, status: marks.append(status))
    event = {'id': 1, 'event_type': 'bot_group_low_health', 'extra_data': '{"group_id": 77}'}
    results = [handlers.process_group_low_health_event(None, None, {}, dict(event, id=i)) for i in range(3)]
    assert results == [True, True, False] and calls == ['reaction_low_health'] * 2 and marks == ['skipped']
    # A useful callout from another group still goes out.
    assert handlers.process_group_oom_event(None, None, {}, {'id': 9, 'event_type': 'bot_group_oom',
                                                             'extra_data': '{"group_id": 78}'})
