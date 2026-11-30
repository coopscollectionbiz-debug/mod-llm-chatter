"""Paid-pass tooling and compatibility fixes (2026-11-28): no network.

- call_llm records provider usage (tokens, reasoning, finish reason);
- an empty OpenAI key falls back to OPENAI_API_KEY (keys stay out of config);
- the paid budget ledger refuses a batch whose worst case does not fit;
- the metering proxy caps requests and never logs content.
"""

import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(TOOLS / 'tests' / 'integration'))

import chatter_llm  # noqa: E402
import llm_compat  # noqa: E402
import paid_budget  # noqa: E402


def completion(text, prompt_tokens=120, completion_tokens=9, reasoning=0, finish='stop'):
    message = SimpleNamespace(content=text, tool_calls=None, refusal=None)
    usage = SimpleNamespace(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                            completion_tokens_details=SimpleNamespace(reasoning_tokens=reasoning),
                            prompt_tokens_details=SimpleNamespace(cached_tokens=0))
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=finish)], usage=usage)


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    llm_compat.reset_compatibility_cache()
    monkeypatch.setattr(chatter_llm, '_breaker', chatter_llm.CircuitBreaker())
    yield
    llm_compat.reset_compatibility_cache()


def config(**extra):
    base = {'LLMChatter.Provider': 'openai', 'LLMChatter.Model': 'gpt-6-luna',
            'LLMChatter.OpenAI.ApiKey': 'test-key-not-real', 'LLMChatter.Temperature': '0.8'}
    base.update(extra)
    return base


def test_call_llm_records_usage_and_finish_reason():
    client = MagicMock()
    client.chat.completions.create.return_value = completion('{"message": "mana sec"}', 812, 11, 0)
    before = chatter_llm.usage_totals()
    metadata = {}
    out = chatter_llm.call_llm(client, 'hi', config(), max_tokens_override=60, label='reactive_reply',
                               metadata=metadata)
    assert out == '{"message": "mana sec"}'
    usage = chatter_llm.last_call_usage()
    assert usage == {'prompt_tokens': 812, 'completion_tokens': 11, 'reasoning_tokens': 0, 'cached_tokens': 0,
                     'finish_reason': 'stop', 'provider_attempts': 1}
    assert metadata['provider_attempts'] == '1'
    # Request-log metadata takes strings only.
    assert metadata['tokens_in'] == '812' and metadata['tokens_out'] == '11' and metadata['finish_reason'] == 'stop'
    after = chatter_llm.usage_totals()
    assert after['calls'] == before['calls'] + 1
    assert after['prompt_tokens'] - before['prompt_tokens'] == 812


def test_usage_missing_is_harmless():
    client = MagicMock()
    message = SimpleNamespace(content='ok', tool_calls=None, refusal=None)
    client.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason='stop')], usage=None)
    assert chatter_llm.call_llm(client, 'hi', config(), label='x') == 'ok'
    assert chatter_llm.last_call_usage() == {'finish_reason': 'stop', 'provider_attempts': 1}


def test_failed_call_clears_last_usage():
    client = MagicMock()
    client.chat.completions.create.side_effect = RuntimeError('down')
    assert chatter_llm.call_llm(client, 'hi', config(), label='x') is None
    assert chatter_llm.last_call_usage() == {}


def test_empty_openai_key_falls_back_to_environment(monkeypatch):
    import openai
    seen = {}

    class FakeOpenAI:
        def __init__(self, **kwargs):
            seen.update(kwargs)
    monkeypatch.setattr(openai, 'OpenAI', FakeOpenAI)
    monkeypatch.setattr(chatter_llm, '_main_client', None)
    monkeypatch.setattr(chatter_llm, '_main_client_provider', None)
    chatter_llm.get_llm_client(config(**{'LLMChatter.OpenAI.ApiKey': '  '}))
    # None lets the SDK read OPENAI_API_KEY itself; the key never enters config.
    assert seen['api_key'] is None
    monkeypatch.setattr(chatter_llm, '_main_client', None)
    chatter_llm.get_llm_client(config(**{'LLMChatter.OpenAI.ApiKey': 'from-config'}))
    assert seen['api_key'] == 'from-config'


def test_bridge_startup_accepts_environment_key(monkeypatch):
    source = (TOOLS / 'llm_chatter_bridge.py').read_text(encoding='utf-8')
    assert "or os.environ.get('OPENAI_API_KEY', '')" in source


def test_budget_ledger_reserves_worst_case_and_books_actuals(tmp_path):
    ledger = paid_budget.Ledger(tmp_path / 'ledger.jsonl', cap=0.01)
    worst = ledger.reserve('a', 'gpt-6-luna', 10, 2000, 200)
    assert worst == pytest.approx((20000 * 0.10 + 2000 * 0.50) / 1e6)
    assert ledger.state()['held'] == pytest.approx(worst)
    ledger.record('a', 'gpt-6-luna', 1500, 20)
    ledger.settle('a')
    state = ledger.state()
    assert state['held'] == 0 and state['requests'] == 1
    assert state['spent'] == pytest.approx((1500 * 0.10 + 20 * 0.50) / 1e6)
    with pytest.raises(paid_budget.BudgetExceeded):
        ledger.reserve('b', 'gpt-4o-mini', 100000, 4000, 400)  # far beyond the $0.01 cap
    # Only counts and dollars are stored.
    for line in (tmp_path / 'ledger.jsonl').read_text().splitlines():
        assert set(json.loads(line)) <= {'ts', 'kind', 'batch', 'model', 'max_requests', 'max_prompt_tokens',
                                         'max_completion_tokens', 'usd', 'prompt_tokens', 'completion_tokens',
                                         'reasoning_tokens', 'estimated'}


def test_metering_proxy_caps_and_logs_no_content(capsys):
    sys.path.insert(0, str(TOOLS / 'tests'))
    import metering_proxy
    from io import BytesIO
    metering_proxy.MAX_REQUESTS = 0
    metering_proxy._count['n'] = 0
    body = json.dumps({'model': 'gpt-6-luna', 'max_completion_tokens': 60, 'reasoning_effort': 'none',
                       'temperature': 0.8, 'messages': [{'role': 'user', 'content': 'secret player text'}]}).encode()
    handler = metering_proxy.MeteringHandler.__new__(metering_proxy.MeteringHandler)
    handler.path = '/v1/chat/completions'
    handler.headers = {'Content-Length': str(len(body)), 'Authorization': 'Bearer not-a-key'}
    handler.rfile = BytesIO(body)
    handler.wfile = BytesIO()
    sent = {}
    handler.send_response = lambda status: sent.setdefault('status', status)
    handler.send_header = lambda *a: None
    handler.end_headers = lambda: None
    handler.do_POST()
    assert sent['status'] == 429  # cap 0: never forwarded upstream
    out = capsys.readouterr().out
    assert 'secret player text' not in out and 'not-a-key' not in out
    logged = json.loads(out.split('meter ', 1)[1])
    assert logged['token_field'] == 'max_completion_tokens' and logged['reasoning_effort'] == 'none'
    assert logged['capped'] is True


# -- timing: reactive replies fit their in-game deadline ----------------------

def test_reactive_delay_fits_the_deadline():
    import random
    import chatter_reply
    random.seed(7)
    cfg = {}
    # Short reply, plenty of time: human-like 1-6 s, shorter than the old fixed 4-8 s floor.
    delays = [chatter_reply.reactive_delay('80.', cfg, remaining=20) for _ in range(200)]
    assert all(1.0 <= d <= 6.0 for d in delays) and max(delays) < 4.0
    # Long reply: still capped at 6 s.
    assert all(chatter_reply.reactive_delay('x' * 400, cfg, remaining=30) <= 6.0 for _ in range(50))
    # Party: 12 s expiry, pickup and the model used 8 s -> at most 4 - 2.5 margin = 1.5 s.
    assert all(chatter_reply.reactive_delay('on my way over', cfg, remaining=4.0) <= 1.5 for _ in range(50))
    # Nothing left: send at once rather than after the deadline.
    assert chatter_reply.reactive_delay('ok', cfg, remaining=1.0) == 0.0
    # Unknown deadline: plain typing delay.
    assert 1.0 <= chatter_reply.reactive_delay('sure', cfg) <= 6.0


def test_reactive_paths_use_deadline_aware_delay():
    for name in ('chatter_group.py', 'chatter_whisper.py'):
        source = (TOOLS / name).read_text(encoding='utf-8')
        assert 'reactive_delay(result.message' in source and 'remaining=remaining_seconds(result)' in source
    assert 'reactive_delay(msg1' in (TOOLS / 'chatter_general.py').read_text(encoding='utf-8')


def test_remaining_seconds_reads_generation_stats():
    import chatter_reply
    assert chatter_reply.remaining_seconds(SimpleNamespace(stats={'deadline_ms': 4500})) == 4.5
    assert chatter_reply.remaining_seconds(SimpleNamespace(stats={})) is None


# -- turn-taking: a newer human line drops a queued Party/General reply --------

def test_delivery_drops_reply_superseded_by_a_human_line():
    src = TOOLS.parent / 'src'
    delivery = (src / 'LLMChatterDelivery.cpp').read_text(encoding='utf-8')
    shared = (src / 'LLMChatterShared.cpp').read_text(encoding='utf-8')
    player = (src / 'LLMChatterPlayer.cpp').read_text(encoding='utf-8')
    # Party and General check whether the newer line resolved the question
    # (test_party_resolution.py, test_general_turns.py) before sending.
    assert delivery.count('ReactiveTurnSuperseded(row.reactiveAudience, row.reactiveTurn)') == 0
    assert delivery.count('PartyReplyDropReason(row.reactiveAudience, row.reactiveTurn)') == 1
    assert delivery.count('ReactiveReplyDropReason(row.reactiveAudience, row.reactiveTurn)') == 1
    # Every stored human reactive line is noted ...
    assert 'if (!isBot)\n        NoteReactiveHumanLine(audience, speaker->GetGUID().GetCounter(), message);' in shared
    # ... and General stores (and notes) every line before its cooldown/chance gates return early.
    general = player.index('StoreReactiveChat(audience, player, false, safeMsg);')
    assert player.index('_generalChatCooldownsMutex);', general) - general < 2500  # the cooldown follows the note
