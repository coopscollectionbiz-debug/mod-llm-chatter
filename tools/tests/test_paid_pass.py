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
                     'finish_reason': 'stop'}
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
    assert chatter_llm.last_call_usage() == {'finish_reason': 'stop'}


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
