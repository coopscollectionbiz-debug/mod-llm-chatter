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
    assert params == (300, 11, 21, b'whisper:1:11:21', 'whisper', 'provide_supplies', 'water', '', '', 15)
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
    for check in ('IsPlayerBot(bot)', 'IsPlayerBot(requester)', 'AudienceHolds(action, requester, bot)',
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
    assert ('"SELECT id, bot_guid, requester_guid, audience, intent, supplies, channel, destination, buff "\n'
            '        "FROM llm_chatter_bot_actions "') in text
    holds = _function(text, 'bool AudienceHolds(')
    for binding in ('WhisperReactiveAudience(requester, bot)', 'ReactiveProcessEpochId()', 'group->GetGUID()'):
        assert binding in holds, binding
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
    # The bot side is accepted only after the requester accepted, through the guarded decision,
    # and only while awaiting the requester's answer.
    assert text.count('HandleAcceptTradeOpcode') == 1
    await_trade = _function(text, 'bool StepAwaitTrade(')
    assert 'HandleAcceptTradeOpcode' in await_trade
    assert (await_trade.index('theirs->IsAccepted()') < await_trade.index('ShouldAcceptForBot(accept)')
            < await_trade.index('HandleAcceptTradeOpcode'))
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


# ---------------------------------------------------------------------------
# Party chat and /say
# ---------------------------------------------------------------------------

BOTS = [dict(bot_guid=20, bot_name='Flint', **{'class': 1}, healer=False),
        dict(bot_guid=21, bot_name='Ash', **{'class': 5}, healer=True),
        dict(bot_guid=22, bot_name='Vex', **{'class': 8}, healer=False)]


def test_addressing_by_name_anywhere_in_the_line():
    assert actions.address_of('Ash, can you top me off?', ['Ash', 'Vex']) == ('can you top me off?', 'Ash')
    assert actions.address_of('@vex got any water?', ['Ash', 'Vex']) == ('got any water?', 'Vex')
    assert actions.address_of('can you top me off Ash?', ['Ash'])[1] == 'Ash'
    assert actions.address_of('can you top me off?', ['Ash'])[1] is None
    # Partial words never address a bot.
    assert actions.address_of('ashes everywhere, heal pls', ['Ash'])[1] is None


def test_unaddressed_requests_go_to_the_bot_that_can_serve_them():
    heal = actions.ActionIntent('heal_requester')
    water = actions.ActionIntent('provide_supplies', 'water')
    assert actions.choose_bot(heal, BOTS)['bot_name'] == 'Ash'
    assert actions.choose_bot(water, BOTS)['bot_name'] == 'Vex'
    # Healer role missing (strategy set after join): fall back to a healing class.
    no_role = [dict(b, healer=False) for b in BOTS]
    assert actions.choose_bot(heal, no_role)['bot_name'] == 'Ash'
    # Nobody able: no action, the line stays conversation.
    assert actions.choose_bot(water, BOTS[:2]) is None
    assert actions.choose_bot(heal, [BOTS[0], BOTS[2]]) is None
    # Addressed: that bot, even if it cannot (the worldserver answers truthfully).
    assert actions.choose_bot(heal, BOTS, 'Flint')['bot_name'] == 'Flint'


def group_action(message, *, channel='party', model_reply=HEAL, other_names=(), admitted=True, bots=BOTS):
    db = MagicMock()
    event = {'id': 400, 'subject_guid': 11, 'created_at': 'ts'}
    reserve = MagicMock(return_value=nullcontext(admitted))
    with ExitStack() as stack:
        stack.enter_context(patch('chatter_llm.quick_llm_analyze', return_value=model_reply))
        queue = stack.enter_context(patch.object(actions, 'queue_action', return_value=True))
        admit = stack.enter_context(patch.object(actions, 'admit_turn', return_value=admitted))
        suppress = stack.enter_context(patch.object(actions, 'suppress_say_replies'))
        stack.enter_context(patch('chatter_group_state._mark_event'))
        result = actions.try_group_action(
            db, object(), {'LLMChatter.Actions.Enable': '1', 'LLMChatter.Whisper.Enable': '1'}, event=event,
            channel=channel, message=message, bots=bots, other_names=other_names,
            audience='party:1:7:3:0:0:11,20,21,22,' if channel == 'party' else 'say:1:11', turn='1:400',
            reserve=reserve if channel == 'party' else None)
    return result, queue, reserve, admit, suppress


def test_party_request_queues_for_the_right_bot_through_party_admission():
    result, queue, reserve, _, suppress = group_action('can you top me off?')
    assert result is True
    kwargs = queue.call_args.kwargs
    assert (kwargs['channel'], kwargs['bot_guid'], kwargs['requester_guid']) == ('party', 21, 11)
    assert kwargs['audience'] == 'party:1:7:3:0:0:11,20,21,22,'
    reserve.assert_called_once_with(21)
    suppress.assert_not_called()


def test_party_supplies_request_goes_to_the_mage_and_named_bot_wins():
    assert group_action('got any water?', model_reply=supplies('water'))[1].call_args.kwargs['bot_guid'] == 22
    result, queue, *_ = group_action('Flint, can you top me off?')
    assert queue.call_args.kwargs['bot_guid'] == 20


def test_party_non_requests_and_lines_for_other_players_fall_through():
    assert group_action("I've got water, thanks", model_reply=supplies('water'))[0] is None
    assert group_action('Nell, can you top me off?', other_names=('Nell',))[0] is None
    # No mage in the group: nobody is volunteered.
    assert group_action('got any water?', model_reply=supplies('water'), bots=BOTS[:2])[0] is None


def test_party_turn_already_taken_does_not_queue():
    result, queue, *_ = group_action('can you top me off?', admitted=False)
    assert result is False
    queue.assert_not_called()


def test_say_request_binds_the_chosen_bot_and_silences_proximity_reply():
    result, queue, _, admit, suppress = group_action('can you top me off?', channel='say')
    assert result is True
    kwargs = queue.call_args.kwargs
    assert kwargs['channel'] == 'say' and kwargs['audience'] == 'say:1:11:21'
    admit.assert_called_once()
    suppress.assert_called_once_with(admit.call_args.args[0], 11, 'ts')


def say_event(audience='say:1:11', subject=11, message='can you top me off?', bots=BOTS):
    return {'id': 401, 'subject_guid': subject, 'created_at': 'ts', 'extra_data': json.dumps({
        'reactive_audience': audience, 'reactive_turn': '1:401', 'player_name': 'Nell',
        'player_message': message, 'bots': bots})}


def test_say_event_rejects_forged_or_disabled_input():
    config = {'LLMChatter.Actions.Enable': '1', 'LLMChatter.Whisper.Enable': '1'}
    with patch('chatter_group_state._mark_event') as mark, patch.object(actions, 'try_group_action') as act:
        assert not actions.process_bot_action_say_event(MagicMock(), object(), config, say_event(subject=99))
        assert not actions.process_bot_action_say_event(MagicMock(), object(), config, say_event(audience='x'))
        assert not actions.process_bot_action_say_event(MagicMock(), object(), {}, say_event())
        assert not actions.process_bot_action_say_event(MagicMock(), object(), config, say_event(message='follow'))
        act.assert_not_called()
        assert all(call.args[2] == 'skipped' for call in mark.call_args_list)


def test_say_event_routes_to_group_action():
    config = {'LLMChatter.Actions.Enable': '1', 'LLMChatter.Whisper.Enable': '1'}
    with patch('chatter_group_state._mark_event'), patch.object(actions, 'try_group_action',
                                                                return_value=True) as act:
        assert actions.process_bot_action_say_event(MagicMock(), object(), config, say_event())
    assert act.call_args.kwargs['channel'] == 'say' and act.call_args.kwargs['audience'] == 'say:1:11'


def test_party_actions_run_before_the_social_decision():
    group_src = (TESTS.parent / 'chatter_group.py').read_text(encoding='utf-8')
    handler = group_src[group_src.index('def process_group_player_msg_event('):]
    assert handler.index('try_group_action(') < handler.index('_decide_party_turn(')
    assert handler.index("_is_playerbot_command(raw_player_message") < handler.index('try_group_action(')


def test_say_hook_filters_before_queueing():
    hook = _function(_executor(), 'void HandlePlayerSayActionRequest(')
    queue = hook.index('QueueChatterEvent(')
    for guard in ('_actionsEnable', 'CHAT_MSG_SAY', 'LANG_ADDON', 'IsPlayerBot(player)', 'GetGroup()',
                  'IsLikelyPlayerbotControlCommand(text)', 'HasActionWords(', 'CONFIG_LISTEN_RANGE_SAY',
                  'IsPlayerBot(member)', 'GetTeamId()', '_whisperCooldownSeconds'):
        assert hook.index(guard) < queue, guard
    combat = (SRC / 'LLMChatterGroupCombat.cpp').read_text(encoding='utf-8')
    assert 'HandlePlayerSayActionRequest(player, type, lang, msg);' in combat


def test_replies_go_back_where_the_request_was_made():
    reply = _function(_executor(), 'void Reply(RunningAction const& action')
    for send in ('bot->Whisper(', 'SendPartyMessageInstant(', 'bot->Say('):
        assert send in reply, send
    assert reply.index('AudienceHolds(') < reply.index('bot->Whisper(')


# ---------------------------------------------------------------------------
# Healthstones and portals
# ---------------------------------------------------------------------------

def portal(city):
    return json.dumps({'intent': 'open_portal', 'supplies': 'none', 'destination': city})


STONE = '{"intent": "provide_healthstone", "supplies": "none"}'


@pytest.mark.parametrize('message, reply, intent, destination', [
    ('can I get a healthstone?', STONE, 'provide_healthstone', 'none'),
    ('cookie pls', STONE, 'provide_healthstone', 'none'),
    ('port to sw?', portal('stormwind'), 'open_portal', 'stormwind'),
    ('can I get a portal to Dal?', portal('dalaran'), 'open_portal', 'dalaran'),
    ('port to IF pls', portal('ironforge'), 'open_portal', 'ironforge'),
    ('any chance of a port to shatt', portal('shattrath'), 'open_portal', 'shattrath'),
    ('portal?', portal('none'), 'open_portal', 'none'),
])
def test_healthstone_and_portal_requests(message, reply, intent, destination):
    result, _ = classify(message, reply)
    assert (result.intent, result.destination) == (intent, destination)


def test_the_city_comes_from_the_words_not_the_model():
    assert classify('port to sw?', portal('dalaran'))[0].destination == 'stormwind'
    assert classify('portal pls', portal('orgrimmar'))[0].destination == 'none'
    # Two cities named: ask instead of guessing.
    assert classify('port to sw or dal?', portal('stormwind'))[0].destination == 'none'
    # A model naming a city that does not exist never reaches the row.
    assert classify('portal to narnia?', portal('narnia'))[0].destination == 'none'


@pytest.mark.parametrize('message', [
    'want a healthstone?', 'I have a healthstone', "I've got a cookie, thanks", 'what if we port later',
    'support pls', 'he said "port to sw?" lol',
])
def test_stone_and_portal_non_requests_never_reach_the_model(message):
    result, model = classify(message, portal('stormwind'))
    assert not result.is_action
    model.assert_not_called()


def test_model_cannot_swap_a_stone_for_a_portal():
    assert not classify('can I get a healthstone?', portal('stormwind'))[0].is_action
    assert not classify('port to sw?', STONE)[0].is_action


def test_stones_go_to_warlocks_and_portals_to_mages():
    lock = dict(bot_guid=23, bot_name='Morv', **{'class': 9}, healer=False)
    bots = BOTS + [lock]
    assert actions.choose_bot(actions.ActionIntent('provide_healthstone'), bots)['bot_name'] == 'Morv'
    assert actions.choose_bot(actions.ActionIntent('open_portal', destination='stormwind'), bots)['bot_name'] == 'Vex'
    assert actions.choose_bot(actions.ActionIntent('provide_healthstone'), BOTS) is None


def test_portal_row_stores_the_destination():
    db = MagicMock()
    cursor = db.cursor.return_value.__enter__.return_value
    cursor.rowcount = 1
    actions.queue_action(db, event_id=500, requester_guid=11, bot_guid=22, audience='whisper:1:11:22',
                         action=actions.ActionIntent('open_portal', 'none', 'model', 'stormwind'), config={})
    assert cursor.execute.call_args.args[1][7] == 'stormwind'
    actions.queue_action(db, event_id=501, requester_guid=11, bot_guid=22, audience='whisper:1:11:22',
                         action=actions.ActionIntent('open_portal', 'none', 'model', 'none'), config={})
    assert cursor.execute.call_args.args[1][7] == ''


def test_portal_and_stone_execution_stays_in_trusted_code():
    text = _executor()
    portal_step = _function(text, 'bool StepPortal(')
    cast = portal_step.index('ai->CastSpell(spell, bot)')
    for guard in ('Outcome::PortalWhere', 'Outcome::PortalWrongFaction', 'HasSpell(spell)', 'IsInCombat()',
                  'Outcome::PortalTooFar', 'CanCastSpell(spell, bot)'):
        assert portal_step.index(guard) < cast, guard
    # Success only when the portal object exists after the cast.
    assert 'FindOwnPortal(bot, spell)' in portal_step
    finder = _function(text, 'GameObject* FindOwnPortal(')
    for check in ('SPELL_EFFECT_TRANS_DOOR', 'GetOwnerGUID() == bot->GetGUID()', 'GetSpellId() == spell'):
        assert check in finder, check
    policy = (SRC / 'LLMChatterActionPolicy.h').read_text(encoding='utf-8')
    assert 'inline uint32_t PortalSpellFor(' in policy and 'inline bool IsHealthstoneEntry(' in policy
    assert '"create healthstone"' in _function(text, 'char const* CreateActionFor(')
    open_trade = _function(text, 'bool StepOpenTrade(')
    assert 'EQUIP_ERR_ITEM_MAX_LIMIT_CATEGORY_COUNT_EXCEEDED' in open_trade


# ---------------------------------------------------------------------------
# Buffs (paladin blessings deliberately excluded)
# ---------------------------------------------------------------------------

def buff(kind):
    return json.dumps({'intent': 'buff_requester', 'supplies': 'none', 'buff': kind})


@pytest.mark.parametrize('message, reply, kind', [
    ('Fort me, please', buff('fortitude'), 'fortitude'),
    ('can I get AI?', buff('arcane_intellect'), 'arcane_intellect'),
    ('int pls', buff('arcane_intellect'), 'arcane_intellect'),
    ('motw pls', buff('mark_of_the_wild'), 'mark_of_the_wild'),
    ('can you shadow prot me?', buff('shadow_protection'), 'shadow_protection'),
    ('thorns on me pls', buff('thorns'), 'thorns'),
    ('buff me?', buff('any'), 'any'),
    ('fort fell off, rebuff pls', buff('fortitude'), 'fortitude'),
])
def test_buff_requests(message, reply, kind):
    result, _ = classify(message, reply)
    assert (result.intent, result.buff) == ('buff_requester', kind)


@pytest.mark.parametrize('message', ['I already have Fort', 'want fort?', 'can I get kings?', 'bless me with might pls'])
def test_buff_non_requests_and_blessings_never_reach_the_model(message):
    result, model = classify(message, buff('fortitude'))
    assert not result.is_action
    model.assert_not_called()


def test_buff_words_decide_the_buff_and_the_target():
    # The model cannot pick a buff nobody named.
    assert classify('Fort me, please', buff('mark_of_the_wild'))[0].buff == 'fortitude'
    for message in ('fort the tank pls', 'buff my pet?', 'can you buff everyone?'):
        result, _ = classify(message, buff('fortitude'))
        assert not result.is_action and result.reason == 'buff_for_someone_else', message


def test_buffs_go_to_the_class_that_has_them():
    priest = dict(bot_guid=30, bot_name='Lumi', **{'class': 5}, healer=False)
    druid = dict(bot_guid=31, bot_name='Oak', **{'class': 11}, healer=False)
    bots = [BOTS[2], priest, druid]   # mage, priest, druid
    pick = lambda kind: actions.choose_bot(actions.ActionIntent('buff_requester', buff=kind), bots)['bot_name']
    assert pick('fortitude') == 'Lumi' and pick('shadow_protection') == 'Lumi'
    assert pick('arcane_intellect') == 'Vex'
    assert pick('mark_of_the_wild') == 'Oak' and pick('thorns') == 'Oak'
    assert pick('any') == 'Lumi'
    assert actions.choose_bot(actions.ActionIntent('buff_requester', buff='fortitude'), [BOTS[2]]) is None


def test_buff_row_stores_the_buff():
    db = MagicMock()
    cursor = db.cursor.return_value.__enter__.return_value
    cursor.rowcount = 1
    actions.queue_action(db, event_id=600, requester_guid=11, bot_guid=30, audience='whisper:1:11:30',
                         action=actions.ActionIntent('buff_requester', 'none', 'model', buff='fortitude'), config={})
    assert cursor.execute.call_args.args[1][8] == 'fortitude'


def test_buff_execution_checks_before_casting_and_after():
    step = _function(_executor(), 'bool StepBuff(')
    cast = step.index('ai->CastSpell(spell, requester)')
    for guard in ('Outcome::AlreadyBuffed', '"spell id"', 'Outcome::BuffTooFar', 'IsWithinLOSInMap(requester)',
                  'CanCastSpell(spell, requester)'):
        assert step.index(guard) < cast, guard
    assert step.index('HasBuff(ai, requester, action.buff) ? Outcome::Buffed') < cast
    start = _function(_executor(), 'void Start(uint32 id')
    assert 'DefaultBuffFor(bot->getClass())' in start and 'BuffClass(action.buff) != bot->getClass()' in start
