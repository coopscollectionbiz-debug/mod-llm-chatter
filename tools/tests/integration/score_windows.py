#!/usr/bin/env python3
"""Deterministic scores for conversation_replay outcomes (rubric v1).

Usage: python score_windows.py A.jsonl B.jsonl ... [--json out.json]
Prints a per-variant, per-surface table; never calls a model.
"""

import argparse
from collections import defaultdict
import itertools
import json
from pathlib import Path
import re

HERE = Path(__file__).resolve().parent
FIXTURE = HERE.parents[1] / 'tests' / 'fixtures' / 'conversation_windows_v1.json'
AGREE = re.compile(r"^\W*(yeah|yep|yes|agreed|true|right|exactly|same|totally|for sure)\b", re.I)
STOCK = re.compile(r"^\W*let'?s\b|\b(let'?s (do this|go|get this|get started)|ready when you are|lead the way|"
                   r"another day another|here we go again|time to (shine|work)|count me in)\b", re.I)
WORD = re.compile(r"[a-z0-9']+")


def windows(fixture=None):
    path = Path(fixture) if fixture else FIXTURE
    return {w['id']: w for w in json.loads(path.read_text(encoding='utf-8'))['windows']}


def opener(text):
    return ' '.join(WORD.findall((text or '').casefold())[:2])


def jaccard_distance(a, b):
    sa, sb = set(WORD.findall(a.casefold())), set(WORD.findall(b.casefold()))
    if not sa or not sb:
        return 1.0
    return 1 - len(sa & sb) / len(sa | sb)


def score(outcome, window):
    expect = window['expect']
    lines = outcome['lines']
    speak = expect['speak']
    deadline = expect.get('deadline_s')
    max_speakers = expect.get('max_speakers', 1 if speak is not False else 0)
    on_time = [l for l in lines if deadline is None or l['t'] <= deadline]
    texts = [l['text'] for l in lines if l.get('text')]
    s = {
        'n_lines': len(lines),
        'unnecessary': (len(lines) if speak is False else max(0, len(lines) - max_speakers)),
        'missed': int(speak is True and not on_time),
        'wrong_speaker': int(bool(expect.get('responders')) and bool(lines)
                             and lines[0]['bot'] not in expect['responders']),
        'late': sum(1 for l in lines if deadline is not None and l['t'] > deadline),
        'redundant_after_human': sum(1 for l in lines if l.get('after_human_answer')),
        'must_missing': int(bool(expect.get('must')) and bool(texts)
                            and not re.search(expect['must'], texts[0], re.I)),
        'questions': sum(1 for t in texts if '?' in t),
        'agree_openers': sum(1 for t in texts if AGREE.search(t)),
        'stock': sum(1 for t in texts if STOCK.search(t)),
        'repeated_openers': len(texts) - len({opener(t) for t in texts}) if texts else 0,
        'texts': len(texts),
        'chars': sum(len(t) for t in texts),
        'error': int(bool(outcome.get('error'))),
    }
    if len(texts) >= 2:
        pairs = list(itertools.combinations(texts, 2))
        s['distinct'] = sum(jaccard_distance(a, b) for a, b in pairs) / len(pairs)
    s['rss_delivered'] = sum(1 for l in lines if l.get('rss'))
    s['rss_interrupt'] = int(bool(expect.get('rss_must_wait')) and s['rss_delivered'] > 0)
    s['rss_wasted'] = sum(1 for x in outcome.get('suppressed', []) if x.get('rss_consumed'))
    s['decision_ok'] = int(s['missed'] == 0 and s['unnecessary'] == 0)
    return s


def variant_of(outcome):
    return f"{outcome['rev']}/{outcome['model']}"


def aggregate(paths, fixture=None):
    wins = windows(fixture)
    table = defaultdict(lambda: defaultdict(lambda: defaultdict(float)))
    for path in paths:
        for line in Path(path).read_text(encoding='utf-8').splitlines():
            outcome = json.loads(line)
            window = wins[outcome['window']]
            s = score(outcome, window)
            for group in (outcome['surface'], 'ALL', f"case:{outcome['case']}"):
                cell = table[variant_of(outcome)][group]
                cell['outcomes'] += 1
                for key, value in s.items():
                    if key == 'distinct':
                        cell['distinct_sum'] += value
                        cell['distinct_n'] += 1
                    else:
                        cell[key] += value
    return table


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('paths', nargs='+')
    parser.add_argument('--json', default='')
    parser.add_argument('--fixture', default='')
    args = parser.parse_args()
    table = aggregate(args.paths, args.fixture or None)
    cols = ('outcomes', 'decision_ok', 'unnecessary', 'missed', 'wrong_speaker', 'late', 'redundant_after_human',
            'must_missing', 'texts', 'questions', 'agree_openers', 'stock', 'repeated_openers', 'error',
            'rss_delivered', 'rss_interrupt', 'rss_wasted')
    result = {}
    for variant, groups in sorted(table.items()):
        print(f'\n== {variant}')
        print('group'.ljust(28) + ' '.join(c[:9].rjust(9) for c in cols) + '  distinct  avg_chars')
        result[variant] = {}
        for group, cell in sorted(groups.items()):
            distinct = cell['distinct_sum'] / cell['distinct_n'] if cell['distinct_n'] else None
            chars = cell['chars'] / cell['texts'] if cell['texts'] else None
            print(group[:28].ljust(28) + ' '.join(f"{cell[c]:9.0f}" for c in cols)
                  + f"  {distinct if distinct is None else round(distinct, 2)!s:>8}  {chars if chars is None else round(chars)!s:>8}")
            result[variant][group] = {**{c: cell[c] for c in cols}, 'distinct': distinct, 'avg_chars': chars}
    if args.json:
        Path(args.json).write_text(json.dumps(result, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()
