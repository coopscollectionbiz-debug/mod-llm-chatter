#!/usr/bin/env python3
"""Blinded MODEL review (not human) of tone_replay outputs: tone fit, unearned positivity, voice contrast.

For each (window, sample) present in every given file, the grader sees the
event, each speaker's profile summary and each variant's lines (labels
shuffled; no revision or model names). Paid; ledger-booked.
Usage: python tone_grade.py A.jsonl B.jsonl --out grades.jsonl --max-requests 60 --batch NAME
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

FIXTURE = HERE.parents[1] / 'tests' / 'fixtures' / 'tone_windows_v1.json'
PROFILES = {'sociable': 'warm, talkative, friendly', 'sarcastic': 'sarcastic, confident, not very agreeable',
            'serious': 'serious, terse, helpful', 'independent': 'unfriendly, quiet, minimal, independent'}
SYSTEM = """You review chat lines written by World of Warcraft bots that should feel like ordinary human players.
For one moment, each variant shows what two different bots said (or "(nothing)"). Judge every line on its own
and the pair as a whole. A plain answer, a correction without praise, mild frustration, dryness or saying little
are all fine when they fit. Warmth or enthusiasm is right only when the moment earns it and it fits the profile.
Return ONLY JSON: {"variants": {"<label>": {"lines": {"<bot>": {"tone_fit": 1-5, "in_character": 1-5,
"unearned_positivity": true|false, "reflexive_agreement": true|false, "stock_encouragement": true|false,
"assistant_like": true|false}}, "voices_distinct": 1-5}}}"""


def describe(window):
    kind = window['kind']
    return {
        'kill': lambda: f"The party just killed {window['creature']} ({'the final boss' if window['boss'] else 'ordinary trash'}).",
        'loot': lambda: f"{window['looter']} looted {window['item']} (quality {window['quality']}).",
        'levelup': lambda: f"{window['leveler']} just reached level {window['level']}.",
        'rez': lambda: 'The bot was just resurrected after a messy wipe.',
        'wipe': lambda: f"The whole party just wiped to {window['killer']}.",
        'quest_complete': lambda: f"The group turned in a routine quest, {window['quest']}.",
        'welcome': lambda: f"{window['newcomer']} just joined the party.",
        'party_reply': lambda: (f"{window['asker']} said in party: \"{window['text']}\"" +
                       (f" (Fact: {window['fact']})" if window.get('fact') else '')),
        'general_reply': lambda: f"A stranger, {window['asker']}, asked in General: \"{window['text']}\"",
        'guild_reply': lambda: f"A familiar guildmate, {window['asker']}, asked in guild: \"{window['text']}\"",
        'rss': lambda: f"Ambient General chat; the bot may mention a news item: \"{window['title']}\" ({window['source']}).",
    }[kind]()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('paths', nargs='+')
    parser.add_argument('--out', required=True)
    parser.add_argument('--max-requests', type=int, default=60)
    parser.add_argument('--batch', default='')
    args = parser.parse_args()
    data = json.loads(FIXTURE.read_text(encoding='utf-8'))
    windows = {w['id']: w for w in data['windows']}
    grouped = defaultdict(lambda: defaultdict(dict))
    for path in args.paths:
        for line in Path(path).read_text(encoding='utf-8').splitlines():
            row = json.loads(line)
            grouped[(row['window'], row['sample'])][f"{row['rev']}/{row['model']}"][row['speaker']] = row['text']
    variants = sorted({v for g in grouped.values() for v in g})
    items = [(k, g) for k, g in sorted(grouped.items()) if set(g) == set(variants)]
    client = __import__('openai').OpenAI(api_key=os.environ['OPENAI_API_KEY'], max_retries=0, timeout=60)
    ledger = paid_budget.Ledger()
    batch = args.batch or f'tone-grade-{int(time.time())}'
    n = min(args.max_requests, len(items))
    ledger.reserve(batch, 'gpt-6-luna', n, 2500, 1200)
    with open(args.out, 'w', encoding='utf-8') as handle:
        for (wid, sample), group in items[:n]:
            window = windows[wid]
            order = list(variants)
            random.Random(f'{wid}|{sample}').shuffle(order)
            labels = {v: chr(65 + i) for i, v in enumerate(order)}
            profiles = '; '.join(f"{name}: {PROFILES[data['speakers'][name]['archetype']]}" for name in window['speakers'])
            body = (f"Moment: {describe(window)}\nProfiles: {profiles}\n\n" + '\n\n'.join(
                f"Variant {labels[v]}:\n" + '\n'.join(f"  {name}: {group[v].get(name) or '(nothing)'}"
                                                     for name in window['speakers']) for v in order))
            try:
                response = client.chat.completions.create(
                    model='gpt-6-luna', reasoning_effort='low', max_completion_tokens=1200,
                    response_format={'type': 'json_object'},
                    messages=[{'role': 'system', 'content': SYSTEM}, {'role': 'user', 'content': body}])
                ledger.record(batch, 'gpt-6-luna', response.usage.prompt_tokens, response.usage.completion_tokens)
                verdict = json.loads(response.choices[0].message.content)['variants']
            except Exception as error:
                print('grade failed', wid, sample, type(error).__name__)
                continue
            handle.write(json.dumps({'window': wid, 'sample': sample, 'kind': window['kind'], 'earned': window['earned'],
                                     'grades': {v: verdict.get(labels[v]) for v in order}}) + '\n')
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
            for group in ('ALL', row['kind']):
                cell = cells[(group, variant)]
                for bot, g in (grade.get('lines') or {}).items():
                    if not isinstance(g, dict):
                        continue
                    for key in ('tone_fit', 'in_character'):
                        if isinstance(g.get(key), (int, float)):
                            cell[key].append(g[key])
                    for key in ('unearned_positivity', 'reflexive_agreement', 'stock_encouragement', 'assistant_like'):
                        cell[key].append(1 if g.get(key) is True else 0)
                if isinstance(grade.get('voices_distinct'), (int, float)):
                    cell['voices_distinct'].append(grade['voices_distinct'])
    mean = lambda xs: f"{sum(xs) / len(xs):.2f}" if xs else '-'  # noqa: E731
    print(f"{'group':16}{'variant':26}{'lines':>6}{'fit':>6}{'char':>6}{'unearned':>9}{'agree':>7}{'encour':>7}"
          f"{'assist':>7}{'distinct':>9}")
    for (group, variant), cell in sorted(cells.items()):
        print(f"{group[:16]:16}{variant[:26]:26}{len(cell['tone_fit']):6}{mean(cell['tone_fit']):>6}"
              f"{mean(cell['in_character']):>6}{mean(cell['unearned_positivity']):>9}{mean(cell['reflexive_agreement']):>7}"
              f"{mean(cell['stock_encouragement']):>7}{mean(cell['assistant_like']):>7}{mean(cell['voices_distinct']):>9}")


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--summary':
        summarise(sys.argv[2])
    else:
        main()
