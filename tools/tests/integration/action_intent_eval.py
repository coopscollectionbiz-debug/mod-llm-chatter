#!/usr/bin/env python3
"""Real-model evaluation of the bot-action intent classifier (chatter_actions).

Runs every phrase in tests/fixtures/action_intents.json through the shipped
pipeline (lexical gate -> quick_llm_analyze -> strict parse -> reconcile)
and scores the final action against the expected one. Reported per model:
accuracy, false actions (the costly error: a bot acting on a non-request),
missed requests, wrong item choice, run-to-run stability, gate stops,
empty/invalid model replies and latency.

Paid requests only with BOTH --authorize-paid-requests and OPENAI_API_KEY in
the environment; the worst case is reserved in the paid-call ledger first.
Without them it reports the gate-only (no model) result.

    python tools/tests/integration/action_intent_eval.py --runs 3 --models gpt-6-luna \
        --authorize-paid-requests --json out.json
"""

import argparse
import json
import os
from pathlib import Path
import statistics
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
sys.path.insert(0, str(HERE))

import chatter_actions  # noqa: E402

CASES = json.loads((HERE.parent / 'fixtures' / 'action_intents.json').read_text(encoding='utf-8'))['cases']


def label(result):
    if not result.is_action:
        return 'none'
    if result.intent in ('heal_requester', 'provide_healthstone'):
        return result.intent
    if result.intent == 'open_portal':
        return f'open_portal:{result.destination}'
    if result.intent == 'buff_requester':
        return f'buff_requester:{result.buff}'
    return f'{result.intent}:{result.supplies}'


class UsageClient:
    """OpenAI client wrapper that records usage, latency and raw replies of each call."""

    def __init__(self, client, on_usage=None):
        self._client = client
        self.calls = []
        self.errors = []
        outer = self

        class _Completions:
            def create(self, **kwargs):
                started = time.monotonic()
                try:
                    response = outer._client.chat.completions.create(**kwargs)
                except Exception as exc:
                    # A timed-out request may still be billed: book a conservative estimate.
                    outer.errors.append(type(exc).__name__)
                    if on_usage:
                        on_usage(700, 64, True)
                    raise
                usage = getattr(response, 'usage', None)
                choice = response.choices[0] if response.choices else None
                outer.calls.append({
                    'ms': int((time.monotonic() - started) * 1000),
                    'prompt_tokens': getattr(usage, 'prompt_tokens', 0) or 0,
                    'completion_tokens': getattr(usage, 'completion_tokens', 0) or 0,
                    'finish': getattr(choice, 'finish_reason', None),
                    'raw': (getattr(getattr(choice, 'message', None), 'content', None) or '')[:200],
                })
                if on_usage:
                    on_usage(outer.calls[-1]['prompt_tokens'], outer.calls[-1]['completion_tokens'], False)
                return response

        class _Chat:
            completions = _Completions()

        self.chat = _Chat()


def score(rows):
    total = len(rows)
    wrong = [r for r in rows if r['got'] != r['expect']]
    false_actions = [r for r in wrong if r['expect'] == 'none']
    missed = [r for r in wrong if r['got'] == 'none' and r['expect'] != 'none']
    wrong_kind = [r for r in wrong if r['got'] != 'none' and r['expect'] != 'none']
    return {'total': total, 'correct': total - len(wrong), 'accuracy': round((total - len(wrong)) / total, 3),
            'false_actions': len(false_actions), 'missed_requests': len(missed), 'wrong_kind': len(wrong_kind),
            'errors': [{k: r[k] for k in ('id', 'text', 'expect', 'got', 'reason', 'raw')} for r in wrong]}


def run_model(model, runs, key, on_usage):
    import openai
    config = {'LLMChatter.Provider': 'openai', 'LLMChatter.QuickAnalyze.Model': model,
              'LLMChatter.OpenAI.ApiKey': key}
    client = UsageClient(openai.OpenAI(api_key=key, timeout=15, max_retries=0), on_usage)
    per_run = []
    for _ in range(runs):
        rows = []
        for case in CASES:
            before = len(client.calls)
            result = chatter_actions.classify(client, config, case['text'])
            call = client.calls[-1] if len(client.calls) > before else None
            rows.append({'id': case['id'], 'text': case['text'], 'expect': case['expect'], 'got': label(result),
                         'reason': result.reason, 'raw': call['raw'] if call else None,
                         'model_called': call is not None})
        per_run.append(rows)
    by_id = {}
    for rows in per_run:
        for r in rows:
            by_id.setdefault(r['id'], set()).add(r['got'])
    ms = [c['ms'] for c in client.calls]
    return client.calls, {
        'model': model,
        'runs': [score(rows) for rows in per_run],
        'unstable_cases': sorted(i for i, got in by_id.items() if len(got) > 1),
        'model_calls': len(client.calls),
        'model_errors': client.errors,
        'gate_stops_per_run': sum(not r['model_called'] for r in per_run[0]),
        'empty_or_truncated': sum(1 for c in client.calls if not c['raw'] or c['finish'] == 'length'),
        'latency_ms': {'p50': statistics.median(ms), 'p95': sorted(ms)[max(0, int(len(ms) * 0.95) - 1)],
                       'max': max(ms)} if ms else {},
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--runs', type=int, default=3)
    parser.add_argument('--models', default='gpt-6-luna')
    parser.add_argument('--authorize-paid-requests', action='store_true')
    parser.add_argument('--json', default='')
    args = parser.parse_args()

    gate_rows = []
    for case in CASES:
        ok, reason = chatter_actions.lexical_gate(case['text'])
        gate_rows.append({'id': case['id'], 'text': case['text'], 'expect': case['expect'], 'gate': ok,
                          'reason': reason})
    report = {'cases': len(CASES),
              'gate_blocks_real_request': [r for r in gate_rows if not r['gate'] and r['expect'] != 'none'],
              'gate_stops_non_request': sum(1 for r in gate_rows if not r['gate'] and r['expect'] == 'none')}

    key = os.environ.get('OPENAI_API_KEY', '')
    if args.authorize_paid_requests and key:
        import paid_budget
        ledger = paid_budget.Ledger()
        models = [m.strip() for m in args.models.split(',') if m.strip()]
        report['models'] = []
        for model in models:
            batch = f'action-intent-{model}-{int(time.time())}'
            worst = ledger.reserve(batch, model, args.runs * len(CASES), 700, 64)
            print(f'reserved ${worst:.4f} for {model} ({batch})', flush=True)
            booked = []

            def on_usage(prompt, completion, estimated, batch=batch, model=model, booked=booked):
                booked.append(ledger.record(batch, model, prompt, completion, estimated=estimated))
            try:
                _, result = run_model(model, args.runs, key, on_usage)
                report['models'].append(result)
            finally:
                settled = ledger.settle(batch)
            report['models'][-1]['budget'] = settled
            report['models'][-1]['usd'] = round(sum(booked), 6)
        os.environ.pop('OPENAI_API_KEY', None)
    elif args.authorize_paid_requests:
        sys.exit('paid runs need OPENAI_API_KEY in the environment')

    text = json.dumps(report, indent=1, default=str)
    print(text)
    if args.json:
        Path(args.json).write_text(text, encoding='utf-8')


if __name__ == '__main__':
    main()
