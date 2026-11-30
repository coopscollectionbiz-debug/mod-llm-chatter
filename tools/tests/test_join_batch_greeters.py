"""One greeter per join batch (staging pass 2, P-VOICE-1).

Drives the real process_group_join_batch_event with the database, model and
delivery helpers stubbed: counts greeting model calls, queued greetings and the
existing-member welcome.
"""

from pathlib import Path
import json
import sys

import pytest

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent))

import chatter_group as cg  # noqa: E402
import chatter_variety  # noqa: E402


class Cursor:
    rowcount = 0
    lastrowid = 0

    def execute(self, *a, **k):
        pass

    def fetchone(self):
        return None

    def fetchall(self):
        return []

    def close(self):
        pass


class Db:
    def cursor(self, *a, **k):
        return Cursor()

    def commit(self):
        pass


def run(monkeypatch, bots, greeters=None, group_id=77):
    calls = {'llm': 0, 'greetings': [], 'welcome': 0, 'composition': 0}
    monkeypatch.setattr(cg, '_has_recent_join_greeting', lambda *a, **k: False)
    monkeypatch.setattr(cg, 'assign_bot_traits', lambda *a, **k: {'traits': ['calm', 'kind', 'dry'], 'tone': 'calm'})
    monkeypatch.setattr(cg, 'get_player_zone', lambda *a, **k: (1519, 0))
    monkeypatch.setattr(cg, '_get_recent_chat', lambda *a, **k: [])
    monkeypatch.setattr(cg, 'get_group_members', lambda *a, **k: [])
    monkeypatch.setattr(cg, '_maybe_talent_context', lambda *a, **k: None)
    monkeypatch.setattr(cg, 'build_bot_greeting_prompt', lambda *a, **k: 'prompt')

    def llm(*a, **k):
        calls['llm'] += 1
        return json.dumps({'message': f'hey all {calls["llm"]}'})
    monkeypatch.setattr(cg, 'call_llm', llm)
    monkeypatch.setattr(cg, '_varied_line', lambda kind, message, *a, **k: message)
    monkeypatch.setattr(cg, 'insert_chat_message', lambda db, guid, name, message, **k:
                        calls['greetings'].append(name))
    monkeypatch.setattr(cg, '_store_chat', lambda *a, **k: None)
    monkeypatch.setattr(cg, '_prepare_group_farewell', lambda *a, **k: None)
    monkeypatch.setattr(cg, '_find_existing_welcomer', lambda *a, **k: {'guid': 1, 'name': 'Old'})

    def welcome(*a, **k):
        calls['welcome'] += 1
    monkeypatch.setattr(cg, '_batch_welcome', welcome)

    def composition(*a, **k):
        calls['composition'] += 1
    monkeypatch.setattr(cg, '_maybe_comment_on_composition', composition)
    monkeypatch.setattr(cg, '_mark_event', lambda *a, **k: None)
    config = {'LLMChatter.Memory.Enable': '0', 'LLMChatter.GroupChatter.GreetingsPerMinute': '3'}
    if greeters is not None:
        config['LLMChatter.GroupChatter.JoinBatchGreeters'] = str(greeters)
    event = {'id': 5, 'extra_data': json.dumps({
        'group_id': group_id, 'player_name': 'Tamsin',
        'bots': [{'bot_guid': 100 + i, 'bot_name': f'Bot{i}', 'bot_class': 1, 'bot_race': 1, 'bot_level': 30}
                 for i in range(bots)]})}
    assert cg.process_group_join_batch_event(Db(), None, config, event) is True
    return calls


@pytest.fixture(autouse=True)
def fresh_slots():
    chatter_variety._greetings.clear()
    yield
    chatter_variety._greetings.clear()


def test_batch_of_five_gets_one_greeting_one_welcome_and_one_model_call(monkeypatch):
    calls = run(monkeypatch, 5)
    assert calls['greetings'] == ['Bot0'] and calls['llm'] == 1
    assert calls['welcome'] == 1 and calls['composition'] == 1


def test_zero_restores_previous_behaviour(monkeypatch):
    calls = run(monkeypatch, 5, greeters=0)
    assert calls['greetings'] == ['Bot0', 'Bot1', 'Bot2'] and calls['llm'] == 3   # GreetingsPerMinute 3
    assert calls['welcome'] == 1


def test_back_to_back_batches_share_the_minute_budget(monkeypatch):
    first = run(monkeypatch, 4, group_id=9)           # greeting + welcome: 2 of 3 slots
    second = run(monkeypatch, 4, group_id=9)          # greeting: 3 of 3; no slot left for a welcome
    third = run(monkeypatch, 4, group_id=9)           # nothing: the raid is still filling up
    assert (first['greetings'], first['welcome']) == (['Bot0'], 1)
    assert (second['greetings'], second['welcome']) == (['Bot0'], 0)
    assert (third['greetings'], third['welcome'], third['llm']) == ([], 0, 0)


def test_single_bot_join_is_unchanged(monkeypatch):
    calls = run(monkeypatch, 1)
    assert calls['greetings'] == ['Bot0'] and calls['welcome'] == 1
