"""Requested bot actions: intent recognition and the game-side boundary.

Intent recognition runs the real gate/parse/reconcile code with a scripted
quick-analyze model (no network). The world-side decisions are compiled and
executed from src/LLMChatterActionPolicy.h; the parts that need a running
worldserver are pinned by source contracts on LLMChatterAction.cpp.
"""

from contextlib import ExitStack, nullcontext
import json
from pathlib import Path
import re
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest

TESTS = Path(__file__).resolve().parent
SRC = TESTS.parents[1] / 'src'
ROOT = TESTS.parents[1]
sys.path.insert(0, str(TESTS.parent))
sys.path.insert(0, str(TESTS))
import test_normal_mode_player_chat  # noqa: F401,E402 - optional SDK stubs
import chatter_actions as actions  # noqa: E402
import chatter_whisper as whisper  # noqa: E402
from test_chatter2_cpp_policy import build  # noqa: E402

HEAL = '{"intent": "heal_requester", "supplies": "none"}'
NONE = '{"intent": "none", "supplies": "none"}'


def supplies(kind):
    return json.dumps({'intent': 'provide_supplies', 'supplies': kind})


def classify(message, model_reply):
    model = MagicMock(return_value=model_reply)
    with patch('chatter_llm.quick_llm_analyze', model):
        result = actions.classify(object(), {}, message)
    return result, model


# ---------------------------------------------------------------------------
# Intent recognition
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('message, reply, intent, kind', [
    ('Can you top me off?', HEAL, 'heal_requester', 'none'),
    ('can u top me off pls', HEAL, 'heal_requester', 'none'),
    ('Got any water?', supplies('water'), 'provide_supplies', 'water'),
    ('Can I get food?', supplies('food'), 'provide_supplies', 'food'),
    ('Could I get food and water?', supplies('both'), 'provide_supplies', 'both'),
    # Real-model eval finds: these used to be blocked by the gate.
    ('mind patching me up?', HEAL, 'heal_requester', 'none'),
    ('drinks pls', supplies('water'), 'provide_supplies', 'water'),
    ('food and water please', supplies('both'), 'provide_supplies', 'both'),
    ('wanna top me off?', HEAL, 'heal_requester', 'none'),
])
def test_requests_become_typed_intents(message, reply, intent, kind):
    result, model = classify(message, reply)
    assert (result.intent, result.supplies) == (intent, kind)
    model.assert_called_once()
    assert message in model.call_args.args[2]


@pytest.mark.parametrize('message', [
    "I've got water, thanks",
    "i already have water",
    "I'm full, thanks",
    'He kept whispering "can you top me off?" all night',
    "lol imagine asking a priest to top you off",
    'healing is so boring on this char',
    'that water was tasty',
    # Offers to the bot (real-model eval: both models read "want some water?" as a request).
    'want some water?',
    'you need a heal?',
    'want food? I have extra',
])
def test_statements_quotes_and_discussion_never_reach_the_model(message):
    # Even a model that would wrongly say "heal" never runs.
    result, model = classify(message, HEAL)
    assert not result.is_action
    model.assert_not_called()


def test_model_none_is_respected_for_plausible_questions():
    result, _ = classify('do mages make food?', NONE)
    assert not result.is_action and result.reason == 'model_none'


def test_model_cannot_add_items_or_redirect_heals():
    # Asked for water only: "both" narrows to water, never adds food.
    assert classify('Got any water?', supplies('both'))[0].supplies == 'water'
    # Asked for water, model says food: no action.
    assert not classify('Got any water?', supplies('food'))[0].is_action
    # A heal for someone else is not heal_requester.
    result, _ = classify('can you heal the tank?', HEAL)
    assert not result.is_action and result.reason == 'heal_for_someone_else'
    # Supplies reply to a heal request (or vice versa) is unsupported by the words.
    assert not classify('Can you top me off?', supplies('water'))[0].is_action
    assert not classify('Got any water?', HEAL)[0].is_action


@pytest.mark.parametrize('raw', [
    None, '', 'sure!', '{"intent": "cast_pyroblast"}', '{"intent": "provide_supplies", "supplies": "mana gem"}',
    '{"intent": "provide_supplies"}', '[1, 2]', '{"intent": "heal_requester", "spell_id": 25235',
])
def test_malformed_or_unknown_model_output_is_no_action(raw):
    assert not classify('Can you top me off?', raw)[0].is_action


def test_model_failure_is_no_action():
    with patch('chatter_llm.quick_llm_analyze', side_effect=TimeoutError('provider')):
        assert not actions.classify(object(), {}, 'Got any water?').is_action


def test_flag_requires_whispers_too():
    assert not actions.actions_enabled({})
    assert not actions.actions_enabled({'LLMChatter.Actions.Enable': '1'})
    assert actions.actions_enabled({'LLMChatter.Actions.Enable': '1', 'LLMChatter.Whisper.Enable': '1'})


def test_stored_row_holds_only_typed_fields():
    db = MagicMock()
    cursor = db.cursor.return_value.__enter__.return_value
    cursor.rowcount = 1
    stored = actions.queue_action(db, event_id=300, requester_guid=11, bot_guid=21, audience='whisper:1:11:21',
                                  action=actions.ActionIntent('provide_supplies', 'water', 'model'), config={})
    sql, params = cursor.execute.call_args.args
    assert stored and 'INSERT IGNORE INTO llm_chatter_bot_actions' in sql
    assert params == (300, 11, 21, b'whisper:1:11:21', 'provide_supplies', 'water', 15)
    cursor.rowcount = 0  # the same whisper event again
    assert not actions.queue_action(db, event_id=300, requester_guid=11, bot_guid=21, audience='whisper:1:11:21',
                                    action=actions.ActionIntent('provide_supplies', 'water'), config={})


# ---------------------------------------------------------------------------
# Whisper handler integration
# ---------------------------------------------------------------------------

def whisper_event(message, bot=21, sender=11):
    return {'id': 300, 'subject_guid': sender, 'event_type': 'bot_player_whisper', 'extra_data': json.dumps({
        'reactive_audience': f'whisper:1:{sender}:{bot}', 'reactive_turn': '1:300', 'player_name': 'Nell',
        'player_message': message, 'bot_guid': bot, 'bot_name': 'Ash'})}


def run(message, *, enabled, model_reply=HEAL, stored=True):
    db = MagicMock()
    db.cursor.return_value.fetchone.side_effect = [
        {'name': 'Ash', 'class': 5, 'race': 1, 'level': 24, 'gender': 1}, (8_000_000,)]
    cfg = {'LLMChatter.ChatterMode': 'normal', 'LLMChatter.Whisper.Enable': '1', 'LLMChatter.Memory.Enable': 0,
           'LLMChatter.Knowledge.Enable': '0', 'LLMChatter.Actions.Enable': '1' if enabled else '0'}
    reply = MagicMock()
    reply.message, reply.claims, reply.fallback, reply.stats = 'sure thing', None, False, {}
    with ExitStack() as stack:
        stack.enter_context(patch.object(whisper, 'reserve_whisper_reply', return_value=nullcontext(True)))
        stack.enter_context(patch.object(whisper, 'recent_transcript', return_value=[]))
        stack.enter_context(patch.object(whisper, '_mark_event'))
        insert = stack.enter_context(patch.object(whisper, 'insert_chat_message', return_value=1))
        queue = stack.enter_context(patch.object(whisper, 'queue_action', return_value=stored))
        model = stack.enter_context(patch('chatter_llm.quick_llm_analyze', return_value=model_reply))
        generate = stack.enter_context(patch('chatter_reply.generate_reactive_reply', return_value=reply))
        stack.enter_context(patch('chatter_reply.event_deadline', return_value=None))
        # Reply pacing differs between revisions; pin whichever helper exists.
        stack.enter_context(patch('chatter_reply.reactive_delay', return_value=1, create=True))
        stack.enter_context(patch('chatter_reply.remaining_seconds', return_value=10, create=True))
        stack.enter_context(patch.object(whisper, 'calculate_dynamic_delay', return_value=1, create=True))
        ok = whisper.process_bot_player_whisper_event(db, object(), cfg, whisper_event(message))
    return ok, queue, insert, model, generate


def test_action_request_is_bound_to_the_whisper_pair_and_not_answered_by_the_model():
    ok, queue, insert, _, generate = run('Can you top me off?', enabled=True)
    assert ok
    kwargs = queue.call_args.kwargs
    assert (kwargs['event_id'], kwargs['requester_guid'], kwargs['bot_guid']) == (300, 11, 21)
    assert kwargs['audience'] == 'whisper:1:11:21' and kwargs['action'].intent == 'heal_requester'
    # The game outcome answers; no generated "sure, healing you" line is queued.
    insert.assert_not_called()
    generate.assert_not_called()


def test_flag_off_keeps_ordinary_conversation():
    ok, queue, insert, model, generate = run('Can you top me off?', enabled=False)
    assert ok
    model.assert_not_called()
    queue.assert_not_called()
    generate.assert_called_once()
    insert.assert_called_once()


def test_non_requests_fall_through_to_conversation_with_flag_on():
    ok, queue, insert, model, _ = run("I've got water, thanks", enabled=True)
    assert ok and insert.call_count == 1
    queue.assert_not_called()
    model.assert_not_called()


def test_duplicate_event_does_not_queue_a_second_action_or_reply():
    ok, queue, insert, _, generate = run('Got any water?', enabled=True, model_reply=supplies('water'), stored=False)
    assert not ok
    queue.assert_called_once()
    insert.assert_not_called()
    generate.assert_not_called()


# ---------------------------------------------------------------------------
# Game-side boundary
# ---------------------------------------------------------------------------

def test_action_policy_executes(tmp_path):
    exe, result = build(TESTS / 'cpp' / 'test_bot_actions.cpp', tmp_path)
    if result is None:
        pytest.skip('no C++ compiler available')
    assert result.returncode == 0, result.stdout + result.stderr
    run_result = subprocess.run([str(exe)], capture_output=True, text=True)
    assert run_result.returncode == 0, run_result.stdout
    assert 'all checks passed' in run_result.stdout


def test_action_policy_header_is_game_free():
    includes = re.findall(r'#include\s+[<"]([^>"]+)[>"]', (SRC / 'LLMChatterActionPolicy.h').read_text())
    assert set(includes) <= {'cstdint', 'string_view', 'unordered_map', 'unordered_set'}


def _executor():
    return (SRC / 'LLMChatterAction.cpp').read_text(encoding='utf-8')


def _function(text, signature):
    start = text.index(signature)
    brace = text.index('{', start)
    depth = 0
    for i in range(brace, len(text)):
        depth += {'{': 1, '}': -1}.get(text[i], 0)
        if depth == 0:
            return text[start:i + 1]
    raise AssertionError(signature)


def test_every_step_revalidates_the_pair_before_touching_the_bot():
    step = _function(_executor(), 'bool Step(RunningAction& action)')
    validate = step.index('ValidatePair(')
    owner = step.index('IsOwnerContextFor(bot)')
    dispatch = step.index('switch (action.phase)')
    assert validate < owner < dispatch
    pair = _function(_executor(), 'std::optional<Outcome> ValidatePair(')
    for check in ('IsPlayerBot(bot)', 'IsPlayerBot(requester)', 'WhisperReactiveAudience(requester, bot)',
                  'HasIgnore', 'GetTeamId', 'IsMember(requester->GetGUID())'):
        assert check in pair, check


def test_start_rechecks_eligibility_and_trading_rules_before_any_effect():
    start = _function(_executor(), 'void Start(uint32 id')
    admit = start.index('_registry.Admit(')
    assert start.index('IsWellFormed(') < admit < start.index('ValidatePair(') < start.index('CanServe(')
    assert 'enableRandomBotTrading == 0' in start
    assert 'Admission::DuplicateActive' in start and 'Admission::AlreadySeen' in start


def test_trusted_code_owns_spells_items_and_trades():
    text = _executor()
    # The row's columns are the only request data read from the database.
    assert 'SELECT id, bot_guid, requester_guid, audience, intent, supplies FROM llm_chatter_bot_actions' in text
    # Heals go through Playerbots by name (highest known rank), checked first.
    heal = _function(text, 'bool StepHeal(')
    assert heal.index('CanCastSpell(spell, requester)') < heal.index('CastSpell(spell, requester)')
    assert 'IsNonMeleeSpellCast' in heal and 'DecideHeal(' in heal and 'OnCastUnavailable(' in heal
    # Supplies: existing conjured stacks first, then the Playerbots conjure action.
    gather = _function(text, 'bool StepGather(')
    assert gather.index('FindConjured(') < gather.index('DoSpecificAction(')
    assert 'CONJURE_ATTEMPTS_PER_ITEM' in gather
    # Trade through the core handlers; the bot never accepts on the player's behalf.
    assert 'HandleInitiateTradeOpcode' in text and 'HandleSetTradeItemOpcode' in text
    assert 'HandleAcceptTradeOpcode' not in text
    assert 'ClassifyTradeEnd(' in _function(text, 'bool StepAwaitTrade(')


def test_busy_trades_and_distance_fail_before_initiating():
    open_trade = _function(_executor(), 'bool StepOpenTrade(')
    initiate = open_trade.index('HandleInitiateTradeOpcode')
    for guard in ('Outcome::RequesterTrading', 'Outcome::BotBusy', 'Outcome::TooFarToTrade',
                  'CanStoreItems(', 'Outcome::RequesterBagsFull'):
        assert open_trade.index(guard) < initiate, guard
    assert open_trade.index('GetItemCount(') < initiate  # baseline for the delivery check


def test_executor_is_wired_and_defaults_off():
    world = (SRC / 'LLMChatterWorld.cpp').read_text(encoding='utf-8')
    assert 'UpdateChatterActions();' in world
    config = (SRC / 'LLMChatterConfig.cpp').read_text(encoding='utf-8')
    assert '_whisperChatterEnable && GetChatterOption<bool>("LLMChatter.Actions.Enable", false)' in config
    dist = (ROOT / 'conf' / 'mod_llm_chatter.conf.dist').read_text(encoding='utf-8')
    assert re.search(r'^LLMChatter\.Actions\.Enable = 0$', dist, re.M)
    sql = (ROOT / 'data' / 'sql' / 'characters' / 'updates' / '20261201_bot_action_requests.sql').read_text()
    assert 'UNIQUE KEY `idx_action_event` (`event_id`)' in sql
