"""gpt-4o-mini -> gpt-6-luna migration: mocked provider contracts (no network).

Facts encoded here come from OpenAI's docs, checked 2026-11-27:
- deprecations: gpt-4o-mini-2024-07-18 shuts down 2027-01-14, replacement gpt-6-luna;
- gpt-6-luna model page: Chat Completions supported; reasoning.effort supports
  none, low, medium (default), high, xhigh, max; image input supported.
Whether gpt-6-luna accepts ``temperature`` with effort none is NOT documented
there; the adaptive retry below covers a rejection. Needs a real smoke test.
"""

from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))

import chatter_llm  # noqa: E402
import llm_compat  # noqa: E402
from chatter_constants import DEFAULT_OPENAI_MODEL, DEFAULT_OPENROUTER_MODEL  # noqa: E402


class ProviderError(ValueError):
    def __init__(self, message, status_code=400, body=None):
        super().__init__(message)
        self.status_code = status_code
        self.body = body or {}


def completion(text, finish='stop'):
    message = SimpleNamespace(content=text, tool_calls=None, refusal=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=finish)],
                           usage=SimpleNamespace(prompt_tokens=100, completion_tokens=8))


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    llm_compat.reset_compatibility_cache()
    monkeypatch.setattr(chatter_llm, '_breaker', chatter_llm.CircuitBreaker())
    yield
    llm_compat.reset_compatibility_cache()


def config(**extra):
    base = {'LLMChatter.Provider': 'openai', 'LLMChatter.Model': 'gpt-6-luna',
            'LLMChatter.OpenAI.ApiKey': 'test-key-not-real', 'LLMChatter.Temperature': '0.85'}
    base.update(extra)
    return base


def test_default_and_aliases():
    assert DEFAULT_OPENAI_MODEL == 'gpt-6-luna'
    # An explicit gpt-4o-mini is kept as configured (no silent switch).
    assert chatter_llm.resolve_model('gpt-4o-mini') == 'gpt-4o-mini'
    assert chatter_llm.resolve_model('gpt4o-mini') == 'gpt-4o-mini'
    assert chatter_llm.resolve_model('luna') == 'gpt-6-luna'
    assert chatter_llm.resolve_model('gpt-5.6-luna') == 'gpt-5.6-luna'
    assert DEFAULT_OPENROUTER_MODEL == 'openai/gpt-4o-mini'  # unchanged: OpenRouter availability unverified


def test_gpt6_luna_request_shape_defaults_to_no_reasoning():
    kwargs = chatter_llm.build_compatible_chat_request(
        'openai', 'gpt-6-luna', [{'role': 'user', 'content': 'hi'}], config(), 60, temperature=0.85)
    assert kwargs['model'] == 'gpt-6-luna'
    assert kwargs['max_completion_tokens'] == 60  # no hidden-reasoning multiplier
    assert kwargs['reasoning_effort'] == 'none'
    assert kwargs['temperature'] == 0.85
    assert 'max_tokens' not in kwargs


def test_explicit_effort_wins_and_budgets_for_reasoning():
    kwargs = chatter_llm.build_compatible_chat_request(
        'openai', 'gpt-6-luna', [], config(**{'LLMChatter.OpenAI.ReasoningEffort': 'low'}), 60, temperature=0.85)
    assert kwargs['reasoning_effort'] == 'low'
    assert 'temperature' not in kwargs
    assert kwargs['max_completion_tokens'] == 240  # x4 MaxTokensMultiplier


def test_existing_configs_unchanged():
    mini = chatter_llm.build_compatible_chat_request(
        'openai', 'gpt-4o-mini', [], config(**{'LLMChatter.Model': 'gpt-4o-mini'}), 60, temperature=0.85)
    assert mini == {'model': 'gpt-4o-mini', 'messages': [], 'max_completion_tokens': 60, 'temperature': 0.85}
    five = llm_compat.build_chat_options('openai', 'gpt-5.6-luna', 60, temperature=0.85)
    assert five == {'max_completion_tokens': 60}  # empty effort keeps the model default, as before
    other = llm_compat.build_chat_options('google', 'gemini-3.1-flash-lite', 60, temperature=0.85)
    assert other == {'max_tokens': 60, 'temperature': 0.85}


def test_call_llm_end_to_end_with_mock_client():
    client = MagicMock()
    client.chat.completions.create.return_value = completion('{"message": "on my way"}')
    out = chatter_llm.call_llm(client, 'Say hi.', config(), max_tokens_override=60, label='reaction_kill')
    assert out == '{"message": "on my way"}'
    sent = client.chat.completions.create.call_args.kwargs
    assert sent['model'] == 'gpt-6-luna' and sent['reasoning_effort'] == 'none'
    assert [m['role'] for m in sent['messages']][-1] == 'user'


def test_temperature_rejection_is_retried_once_and_remembered():
    client = MagicMock()
    rejection = ProviderError("Unsupported parameter: 'temperature' is not supported with this model.",
                              body={'error': {'code': 'unsupported_parameter', 'param': 'temperature'}})
    client.chat.completions.create.side_effect = [rejection, completion('{"message": "ok"}'),
                                                  completion('{"message": "again"}')]
    assert chatter_llm.call_llm(client, 'x', config(), max_tokens_override=60, label='reaction_kill')
    calls = client.chat.completions.create.call_args_list
    assert 'temperature' in calls[0].kwargs and 'temperature' not in calls[1].kwargs
    assert chatter_llm.call_llm(client, 'x', config(), max_tokens_override=60, label='reaction_kill')
    assert 'temperature' not in calls[2].kwargs  # learned, not retried again


@pytest.mark.parametrize('response', [
    completion(None, finish='length'),        # budget spent, no text
    completion('', finish='content_filter'),  # refusal-like empty output
])
def test_empty_or_truncated_output_never_manufactures_a_reply(response):
    client = MagicMock()
    client.chat.completions.create.return_value = response
    # Falsy either way; every caller treats a falsy response as silence.
    assert not chatter_llm.call_llm(client, 'x', config(), max_tokens_override=60, label='reaction_kill')


@pytest.mark.parametrize('error', [
    ProviderError('rate limited', status_code=429),
    ProviderError('server error', status_code=503),
    TimeoutError('timed out'),
])
def test_provider_errors_return_silence_without_retry_storm(error):
    client = MagicMock()
    client.chat.completions.create.side_effect = error
    assert chatter_llm.call_llm(client, 'x', config(), max_tokens_override=60, label='reaction_kill') is None
    assert client.chat.completions.create.call_count == 1  # no parameter retry on non-parameter errors


def test_open_circuit_and_spent_deadline_skip_the_provider():
    import time
    client = MagicMock()
    assert chatter_llm.call_llm(client, 'x', config(), label='reaction_kill',
                                deadline=time.monotonic() + 0.1) is None
    assert not client.chat.completions.create.called


def test_retirement_diagnostics():
    assert llm_compat.retirement_notice('openai', 'gpt-4o-mini') == ('2027-01-14', 'gpt-6-luna')
    assert llm_compat.retirement_notice('openai', 'gpt-4o-mini-2024-07-18')
    assert 'openai/gpt-6-luna' in llm_compat.retirement_message('openrouter', 'openai/gpt-4o-mini')
    assert llm_compat.retirement_notice('openai', 'gpt-6-luna') is None
    assert llm_compat.retirement_notice('anthropic', 'claude-haiku-4-5-20251001') is None


def test_healthcheck_model_lifecycle():
    import chatter_healthcheck as hc
    warn = hc._check_model_lifecycle(config(**{'LLMChatter.Model': 'gpt-4o-mini'}))
    assert warn['status'] == 'warn' and '2027-01-14' in warn['message'] and 'gpt-6-luna' in warn['message']
    ok = hc._check_model_lifecycle(config())
    assert ok['status'] == 'pass' and 'reasoning_effort=none' in ok['message']
    assert 'test-key' not in ok['message'] + warn['message']


def test_vision_request_uses_the_same_rules():
    options = llm_compat.build_chat_options('openai', 'gpt-6-luna', 120, reasoning_effort='')
    assert options == {'max_completion_tokens': 120, 'reasoning_effort': 'none'}
