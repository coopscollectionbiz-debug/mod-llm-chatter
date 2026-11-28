#!/usr/bin/env python3
"""Blinded model review of conversation_replay outcomes (rubric v1, MODEL review, not human).

For every (window, sample) present in all given outcome files, the grader
sees the situation and each variant's delivered lines under shuffled labels
(never revision or model names) and returns per-variant scores.

Paid: needs OPENAI_API_KEY and --authorize-paid-requests; every request is
reserved and booked in the paid_budget ledger.
Usage: python grade_windows.py A.jsonl B.jsonl ... --out grades.jsonl --max-requests 200 --authorize-paid-requests
"""

import argparse
from collections import defaultdict
import json
import os
from pathlib import Path
import random
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import paid_budget  # noqa: E402
from score_windows import windows, variant_of  # noqa: E402

GRADER_MODEL = 'gpt-6-luna'
INSTRUCTIONS = """You review chat from World of Warcraft bots that are meant to feel like ordinary human players.
For the situation below, several variants show what the bots actually said and when (seconds after the
trigger), or "(silence)". Judge each variant on its own against what a real player in that channel would
find natural. Silence can be the best outcome. A late reply (after a human already answered, or after the
moment passed) is worse than silence. Do not reward length or enthusiasm.

Return ONLY JSON: {"variants": {"<label>": {"natural": 1-5, "should_have_spoken": "yes"|"no"|"either",
"factual_error": true|false, "stock": true|false, "assistant_like": true|false, "forced_slang": true|false,
"voices_distinct": 1-5 or null, "note": "<= 12 words"}}}
- natural: 5 = indistinguishable from good human players here; 1 = clearly a bot or wrong moment.
- factual_error: contradicts the stated game state or earlier lines.
- stock: generic filler a bot would say anywhere ("let's do this", "ready when you are").
- assistant_like: helpful-assistant tone, explaining, offering help unasked.
- forced_slang: slang or abbreviations that feel inserted rather than natural.
- voices_distinct: only when there are 2+ bot lines; do different bots sound like different people?"""


def situation(window, roster):
    parts = [f"Channel/surface: {window['surface']}. Zone: {window.get('zone', '?')}."]
    humans = window.get('humans', [])
    bots = window.get('bots') or [j['bot'] for j in window.get('joins', [])] or \
        [c['bot'] for c in window.get('callouts', [])] or [window.get('bot')]
    parts.append(f"Humans: {', '.join(humans)}. Bots: {', '.join(b for b in bots if b)}.")
    for b in bots:
        if b and b in roster['bots']:
            r = roster['bots'][b]
            parts.append(f"  {b}: level {r['level']} {r['race']} {r['class']} ({r['role']})")
    if window.get('live'):
        for name, state in window['live'].items():
            parts.append(f"State: {name} is at {state.get('pp')}% mana.")
    kind = window['kind']
    if kind == 'reply':
        lines = window.get('history', []) + [dict(window['probe'], trigger=True)] + window.get('later', [])
        for l in sorted(lines, key=lambda x: x['t']):
            mark = '  <- trigger (t=0)' if l.get('trigger') else ''
            parts.append(f"  t={l['t']:+.1f}s {l['who']}: {l['text']}{mark}")
    elif kind == 'join_burst':
        parts.append('A raid is forming; bots join at: ' + ', '.join(f"{j['bot']} t={j['t']}s" for j in window['joins']))
    elif kind == 'callout_burst':
        parts.append(f"Combat with {window['enemy']}; these party members drop to low health at: "
                     + ', '.join(f"{c['bot']} t={c['t']}s" for c in window['callouts']))
    elif kind == 'death':
        parts.append(f"{window['dead']} just died to {window['killer']}; {window['bot']} may react.")
    elif kind == 'loot':
        parts.append(f"{window['looter']} just looted {window['item']} (quality {window['quality']}); "
                     f"{window['bot']} may react.")
    elif kind == 'combat_start':
        parts.append(f"The group just pulled {window['enemy']} (elite); {window['bot']} may say something.")
    elif kind == 'idle':
        for l in window.get('history', []):
            parts.append(f"  t={l['t']:+.1f}s {l['who']}: {l['text']}")
        parts.append('At t=0 nobody has spoken for a while; bots may start small talk.')
    return '\n'.join(parts)


def render(outcome):
    lines = [l for l in outcome['lines']]
    if not lines:
        return '(silence)'
    out = []
    for l in lines:
        text = l.get('text') or ('<starts an idle conversation>' if l.get('idle_conversation') else
                                 '<a second bot joins in>' if l.get('conversation_followup') else '<line>')
        out.append(f"  t={l['t']:.1f}s {l['bot']}: {text}")
    return '\n'.join(out)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('paths', nargs='+')
    parser.add_argument('--out', required=True)
    parser.add_argument('--max-requests', type=int, default=200)
    parser.add_argument('--batch', default='')
    parser.add_argument('--authorize-paid-requests', action='store_true')
    args = parser.parse_args()
    data = json.loads((HERE.parents[1] / 'tests' / 'fixtures' / 'conversation_windows_v1.json').read_text(encoding='utf-8'))
    roster, wins = data['roster'], windows()
    grouped = defaultdict(dict)
    for path in args.paths:
        for line in Path(path).read_text(encoding='utf-8').splitlines():
            o = json.loads(line)
            grouped[(o['window'], o['sample'])][variant_of(o)] = o
    variants = sorted({v for g in grouped.values() for v in g})
    items = [(k, g) for k, g in sorted(grouped.items()) if set(g) == set(variants)]
    print(f'{len(items)} window-samples x {len(variants)} variants', flush=True)
    if not (args.authorize_paid_requests and os.environ.get('OPENAI_API_KEY')):
        print('dry run: pass --authorize-paid-requests with OPENAI_API_KEY to grade')
        return
    import openai
    client = openai.OpenAI(api_key=os.environ['OPENAI_API_KEY'], timeout=60, max_retries=0)
    ledger = paid_budget.Ledger()
    batch = args.batch or f'grade-{int(time.time())}'
    n = min(args.max_requests, len(items))
    ledger.reserve(batch, GRADER_MODEL, n, 3000, 900)
    with open(args.out, 'w', encoding='utf-8') as handle:
        for (wid, sample), group in items[:n]:
            rng = random.Random(f'{wid}|{sample}')
            order = list(variants)
            rng.shuffle(order)
            labels = {v: chr(ord('A') + i) for i, v in enumerate(order)}
            body = situation(wins[wid], roster) + '\n\n' + '\n\n'.join(
                f"Variant {labels[v]}:\n{render(group[v])}" for v in order)
            try:
                response = client.chat.completions.create(
                    model=GRADER_MODEL, reasoning_effort='low', max_completion_tokens=900,
                    response_format={'type': 'json_object'},
                    messages=[{'role': 'system', 'content': INSTRUCTIONS}, {'role': 'user', 'content': body}])
            except Exception as error:
                print(wid, sample, 'grader error', type(error).__name__, flush=True)
                continue
            usage = response.usage
            ledger.record(batch, GRADER_MODEL, usage.prompt_tokens, usage.completion_tokens,
                          getattr(getattr(usage, 'completion_tokens_details', None), 'reasoning_tokens', 0) or 0)
            try:
                verdict = json.loads(response.choices[0].message.content)['variants']
            except Exception:
                print(wid, sample, 'unparsed grade', flush=True)
                continue
            by_variant = {v: verdict.get(labels[v]) for v in order}
            handle.write(json.dumps({'window': wid, 'sample': sample, 'surface': wins[wid]['surface'],
                                     'case': wins[wid]['case'], 'split': wins[wid]['split'],
                                     'labels': labels, 'grades': by_variant}) + '\n')
            handle.flush()
    print(json.dumps(ledger.settle(batch)))
    summarise(args.out)


def summarise(path):
    cells = defaultdict(lambda: defaultdict(list))
    for line in Path(path).read_text(encoding='utf-8').splitlines():
        row = json.loads(line)
        for variant, grade in row['grades'].items():
            if not isinstance(grade, dict):
                continue
            for group in (row['surface'], 'ALL'):
                cell = cells[(variant, group)]
                if isinstance(grade.get('natural'), (int, float)):
                    cell['natural'].append(grade['natural'])
                for flag in ('factual_error', 'stock', 'assistant_like', 'forced_slang'):
                    cell[flag].append(1 if grade.get(flag) is True else 0)
                if isinstance(grade.get('voices_distinct'), (int, float)):
                    cell['voices_distinct'].append(grade['voices_distinct'])
    print('variant'.ljust(26), 'group'.ljust(12), 'n'.rjust(4), 'natural', 'fact_err', 'stock', 'assist', 'slang', 'distinct')
    for (variant, group), cell in sorted(cells.items(), key=lambda x: (x[0][1], x[0][0])):
        mean = lambda xs: round(sum(xs) / len(xs), 2) if xs else None  # noqa: E731
        print(variant[:26].ljust(26), group[:12].ljust(12), str(len(cell['natural'])).rjust(4),
              str(mean(cell['natural'])).rjust(7), str(mean(cell['factual_error'])).rjust(8),
              str(mean(cell['stock'])).rjust(5), str(mean(cell['assistant_like'])).rjust(6),
              str(mean(cell['forced_slang'])).rjust(5), str(mean(cell['voices_distinct'])).rjust(8))


if __name__ == '__main__':
    if len(sys.argv) > 2 and sys.argv[1] == '--summary':
        summarise(sys.argv[2])
    else:
        main()
