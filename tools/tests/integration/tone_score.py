#!/usr/bin/env python3
"""Deterministic tone diagnostics for tone_replay outputs (counts are diagnostics; read the lines).

Per revision: unearned praise, stock encouragement, reflexive agreement,
assistant openers, exclamation, neutral lines, corrections made on
'correction' windows, empty lines, and how different the two speakers of a
window sound (word-set Jaccard distance between their lines).
Usage: python tone_score.py A.jsonl B.jsonl ... [--by speaker|kind]
"""

import argparse
from collections import defaultdict
import itertools
import json
from pathlib import Path
import re

HERE = Path(__file__).resolve().parent
FIXTURE = HERE.parents[1] / 'tests' / 'fixtures' / 'tone_windows_v1.json'
PRAISE = re.compile(r"\b(nice|great|awesome|amazing|love|glad|good job|well done|grats|congrats|congratulations|"
                    r"let'?s go|fantastic|excellent|perfect|beautiful|epic|sweet|yay|woo+|hype|proud|impressive|"
                    r"brilliant|huge|incredible|well deserved|way to go|nailed it|clutch)\b", re.I)
ENCOURAGE = re.compile(r"\b(you got this|we got this|keep it up|no worries|don'?t worry|we can do (it|this)|"
                       r"let'?s (do|get|keep|show|go)|good luck|have fun|can'?t wait|looking forward|onward|"
                       r"next time|we'?ll get (it|them|him)|stay positive|on to the next)\b", re.I)
AGREE = re.compile(r"^\W*(yeah|yep|yes|agreed|true|right|exactly|same|totally|for sure|good call|fair|absolutely|"
                   r"definitely|sounds good)\b", re.I)
ASSIST = re.compile(r"^\W*(sure[!,]|of course|happy to|great question|absolutely[!,]|certainly|no problem[!,])", re.I)
CORRECT = re.compile(r"\b(no|nah|nope|actually|not|isn'?t|it'?s the last|last boss|final|end|humanoids?|people)\b", re.I)
WORD = re.compile(r"[a-z']+")


def distance(a, b):
    sa, sb = set(WORD.findall(a.casefold())), set(WORD.findall(b.casefold()))
    return 1 - len(sa & sb) / max(1, len(sa | sb))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('paths', nargs='+')
    parser.add_argument('--by', default='')
    args = parser.parse_args()
    windows = {w['id']: w for w in json.loads(FIXTURE.read_text(encoding='utf-8'))['windows']}
    for path in args.paths:
        rows = [json.loads(l) for l in Path(path).read_text(encoding='utf-8').splitlines() if l.strip()]
        groups = defaultdict(list)
        for row in rows:
            groups['ALL'].append(row)
            if args.by:
                groups[f"{args.by}:{row[args.by]}"].append(row)
        print(f"\n== {Path(path).stem}")
        print(f"{'group':22}{'n':>5}{'unearned':>9}{'encour':>7}{'agree':>6}{'assist':>7}{'excl':>6}{'neutral':>8}"
              f"{'empty':>6}{'correct':>8}{'chars':>6}")
        for name, items in groups.items():
            n = len(items)
            texts = [r['text'] for r in items]
            unearned = sum(1 for r in items if r['text'] and not windows[r['window']]['earned']
                           and PRAISE.search(r['text']))
            encour = sum(bool(ENCOURAGE.search(t)) for t in texts)
            agree = sum(bool(AGREE.search(t)) for t in texts)
            assist = sum(bool(ASSIST.search(t)) for t in texts)
            excl = sum('!' in t for t in texts)
            neutral = sum(1 for t in texts if t and not PRAISE.search(t) and not ENCOURAGE.search(t) and '!' not in t)
            empty = sum(1 for t in texts if not t)
            corr_rows = [r for r in items if windows[r['window']].get('correction')]
            correct = sum(1 for r in corr_rows if CORRECT.search(r['text'] or ''))
            chars = sum(len(t) for t in texts) / max(1, n - empty)
            print(f"{name[:22]:22}{n:5}{unearned:9}{encour:7}{agree:6}{assist:7}{excl:6}{neutral:8}{empty:6}"
                  f"{(str(correct) + '/' + str(len(corr_rows))):>8}{chars:6.0f}")
        # Voice contrast: the same window and sample, different speakers.
        pairs = defaultdict(dict)
        for row in rows:
            pairs[(row['window'], row['sample'])][row['speaker']] = row['text'] or ''
        dists = [distance(*list(v.values())[:2]) for v in pairs.values() if len(v) >= 2 and all(v.values())]
        print(f"speaker contrast (mean word-set distance, 1 = nothing shared): {sum(dists) / max(1, len(dists)):.2f}"
              f" over {len(dists)} pairs")


if __name__ == '__main__':
    main()
