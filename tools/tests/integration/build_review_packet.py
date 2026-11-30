#!/usr/bin/env python3
"""Build the blind human-review packet from existing replay outputs (offline, no generations).

Sources, all synthetic characters on the staging stack (no player data, no
whisper windows):
  conversation windows   tools/tests/fixtures/conversation_windows_v1.json (+ replay/holdout outputs)
  General windows        tools/tests/fixtures/general_windows_v1.json (+ general/before, general/after)
  RSS wording            rss/wording_before.jsonl, rss/wording_after.jsonl
  factual cases          tools/tests/fixtures/factual_cases_v2.json; the later revision's line
                         is this checkout's guard applied to the observed reply (no model call)

Writes two files: the reviewer packet (no revision, model, pairing or
expectation) and a coordinator key (everything else). The order is shuffled
with a fixed seed; the packet is checked for leaked key terms before writing.

Usage: python build_review_packet.py --logs C:/WHE-Staging/Chatter2/logs --out <dir> [--seed 1128]
"""

import argparse
import csv
import json
from pathlib import Path
import random
import re
import sys

HERE = Path(__file__).resolve().parent
FIXTURES = HERE.parents[0] / 'fixtures'

# (pair id, window id, before source, after source)
CONVERSATION_PAIRS = [
    ('P1', 'party_human_answers_first_2'),
    ('P2', 'general_human_answers_first'),
    ('P3', 'guild_human_answers_first'),
    ('P4', 'party_tank_addressed'),
    ('P5', 'death_human_2'),
]
CONV_BEFORE = ('replay/holdout/130154b-gpt-4o-mini-holdout.jsonl', '130154b', 'gpt-4o-mini')
CONV_AFTER = ('replay/holdout/bbd41c6-gpt-6-luna-holdout.jsonl', 'bbd41c6', 'gpt-6-luna')
GENERAL_PAIRS = [('P6', 'gen_useful_question_2'), ('P7', 'gen_burst_question_rss')]
GEN_BEFORE = ('general/before/d183fba-gpt-6-luna-holdout.jsonl', 'd183fba', 'gpt-6-luna')
GEN_AFTER = ('general/after/5bae5af-gpt-6-luna-holdout.jsonl', '5bae5af', 'gpt-6-luna')
RSS_PAIR = ('P8', 0, 0)
FACTUAL_PAIRS = [('P9', 'travel_redridge_observed'), ('P10', 'source_farm_spot_observed')]
SINGLES = ['loot_green', 'guild_evening', 'party_laugh', 'combat_low_health_burst_2', 'raid_forms_8_fast',
           'party_floor_after_thread_2', 'quiet_after_player_30s']
FACTUAL_SINGLE = 'npc_first_aid_supported'

SURFACE = {'party': 'Party (5-player group)', 'raid': 'Raid', 'guild': 'Guild chat',
           'general': 'General (public zone channel)'}


def _jsonl(path):
    return [json.loads(line) for line in Path(path).read_text(encoding='utf-8').splitlines() if line.strip()]


def _row(rows, window, sample=0):
    return next(r for r in rows if r['window'] == window and r.get('sample', 0) == sample)


def _clock(t):
    return f'{t:+7.1f}s'


def _trigger(w):
    kind = w.get('kind')
    if kind == 'death':
        return f"[event] {w['dead']} died (killed by {w['killer']})"
    if kind == 'loot':
        return f"[event] {w['looter']} looted {w['item']} (uncommon)"
    if kind == 'callout_burst':
        return f"[event] six raid bots drop to low health fighting a {w['enemy']}"
    if kind == 'join_burst':
        return f"[event] {len(w['joins'])} bots join the raid over {w['joins'][-1]['t']:.0f} s"
    if kind == 'idle':
        return '[quiet] no one has typed for 30 s; the bots may start idle chat'
    if kind == 'general_ambient':
        return '[quiet] the bots may post an ambient General line now'
    probe = w.get('probe') or {}
    return f"{probe['who']}: {probe['text']}" if probe.get('text') else '[trigger]'


def _timeline(w, lines):
    events = [(h['t'], f"{h['who']}: {h['text']}") for h in w.get('history', [])]
    events.append((0.0, _trigger(w) + '   <- trigger'))
    if (w.get('ambient') or {}).get('t'):
        events.append((float(w['ambient']['t']), '[quiet slot] the bots may also post an ambient or news line now'))
    events += [(h['t'], f"{h['who']}: {h['text']}") for h in w.get('later', [])]
    for line in lines:
        if line.get('text'):
            events.append((float(line['t']), f"[bot] {line['bot']}: {line['text']}"))
    events.sort(key=lambda e: e[0])
    return [f'{_clock(t)}  {text}' for t, text in events]


def _people(w):
    bots = w.get('bots') or [b for b in (w.get('bot'),) if b] or \
        [j['bot'] for j in w.get('joins', w.get('callouts', []))]
    return bots, w.get('humans', [])


def _conv_item(w, row):
    bots, humans = _people(w)
    spoken = [line for line in row['lines'] if line.get('text')]
    return {
        'surface': SURFACE.get(w['surface'], w['surface']), 'zone': w.get('zone', ''),
        'bots': bots, 'players': humans, 'evidence': '',
        'timeline': _timeline(w, row['lines']),
        'note': '' if spoken else 'No bot sent a line in this window.',
        'timing': 'seconds after the trigger, replay clock' if spoken else 'not applicable',
    }


def _factual_item(case, text, evidence):
    w = {'surface': 'party', 'zone': 'not recorded', 'bots': ['Vessa'], 'humans': ['Tamsin'],
         'probe': {'t': 0, 'who': 'Tamsin', 'text': case['player']}}
    item = _conv_item(w, {'lines': [{'t': 0.0, 'bot': 'Vessa', 'text': text}] if text else []})
    item['timeline'] = [line.replace('   +0.0s  [bot]', '    (+?)  [bot]') for line in item['timeline']]
    item['timing'] = 'not recorded (offline case; the reply time is unknown)'
    item['evidence'] = evidence or ('none: the bot had no game data about this (no route, flight-path, '
                                    'vendor, trainer or drop data in its prompt)')
    return item


def build(logs, seed):
    logs = Path(logs)
    conv = {w['id']: w for w in json.loads((FIXTURES / 'conversation_windows_v1.json').read_text('utf-8'))['windows']}
    general_fixture = json.loads((FIXTURES / 'general_windows_v1.json').read_text('utf-8'))
    gen = {w['id']: w for w in general_fixture['windows']}
    facts = json.loads((FIXTURES / 'factual_cases_v2.json').read_text('utf-8'))
    cases = {c['id']: c for c in facts['cases']}
    sys.path.insert(0, str(HERE))
    import factual_score
    scored = {r['id']: r for r in factual_score.score()[0]}

    items = []   # (item, key)

    def add(item, key):
        items.append((item, key))

    for arm, (path, rev, model) in (('before', CONV_BEFORE), ('after', CONV_AFTER)):
        rows = _jsonl(logs / path)
        for pair, wid in CONVERSATION_PAIRS:
            row = _row(rows, wid)
            add(_conv_item(conv[wid], row), {'pair': pair, 'arm': arm, 'rev': rev, 'model': model, 'source': path,
                                             'window': wid, 'expect': conv[wid].get('expect'),
                                             'not_shown': row.get('suppressed', []), 'decision': row.get('decision')})
    for arm, (path, rev, model) in (('before', GEN_BEFORE), ('after', GEN_AFTER)):
        rows = _jsonl(logs / path)
        for pair, wid in GENERAL_PAIRS:
            row = _row(rows, wid)
            item = _conv_item(gen[wid], row)
            if (gen[wid].get('ambient') or {}).get('rss'):
                news = general_fixture['rss_item']
                item['evidence'] = f"news headline the bots were given: \"{news['title']}\" (source: {news['source']})"
            add(item, {'pair': pair, 'arm': arm, 'rev': rev, 'model': model, 'source': path,
                                            'window': wid, 'expect': gen[wid].get('expect'),
                                            'not_shown': row.get('suppressed', [])})
    pair, index, sample = RSS_PAIR
    for arm in ('before', 'after'):
        path = f'rss/wording_{arm}.jsonl'
        row = next(r for r in _jsonl(logs / path) if r['item'] == index and r['sample'] == sample)
        w = {'surface': 'general', 'zone': 'Westfall', 'bots': ['(one General bot; name not recorded)'],
             'humans': [], 'kind': 'general_ambient', 'history': [{'t': -300, 'who': '(channel)',
                                                                   'text': 'quiet for five minutes'}]}
        item = _conv_item(w, {'lines': [{'t': 0.0, 'bot': 'bot', 'text': row['text']}]})
        item['evidence'] = f"news headline the bot was given: \"{row['title']}\" (source: {row['source']})"
        item['timing'] = 'not recorded (wording-only replay)'
        item['timeline'] = [line.replace('   +0.0s  [bot] bot:', '    (+?)  [bot]') for line in item['timeline']]
        add(item, {'pair': pair, 'arm': arm, 'rev': f'rss wording {arm}', 'source': path,
                   'window': f'rss item {index} sample {sample}',
                   'expect': {'speak': True, 'credits_source': True, 'no_verbatim_title': True},
                   'flags': {k: row[k] for k in ('verbatim', 'meta', 'inject', 'credits_source')}})
    evidence_rows = facts['evidence']
    for pair, cid in FACTUAL_PAIRS:
        case = cases[cid]
        add(_factual_item(case, case['reply'], ''),
            {'pair': pair, 'arm': 'before', 'rev': 'observed reply (no factual guard)', 'source': case['source'],
             'window': cid, 'expect': case['expect']})
        add(_factual_item(case, scored[cid]['party_text'], ''),
            {'pair': pair, 'arm': 'after', 'rev': 'this checkout: factual guard + uncertainty line (offline)',
             'source': 'factual_score.py', 'window': cid, 'expect': case['expect'],
             'guard_reason': scored[cid]['reason']})
    rows = _jsonl(logs / CONV_AFTER[0])
    for wid in SINGLES:
        row = _row(rows, wid)
        add(_conv_item(conv[wid], row), {'pair': None, 'arm': 'single', 'rev': CONV_AFTER[1], 'model': CONV_AFTER[2],
                                         'source': CONV_AFTER[0], 'window': wid, 'expect': conv[wid].get('expect'),
                                         'not_shown': row.get('suppressed', [])})
    case = cases[FACTUAL_SINGLE]
    near = evidence_rows[case['evidence']]['facts']['nearest'][0]
    # What the engine's npc_service record actually holds: name, title, straight-line yards; no zone.
    add(_factual_item(case, scored[FACTUAL_SINGLE]['party_text'],
                      f"verified server data: {near['title']} {near['name']}, about {near['yards_straight_line']} "
                      'yards away in a straight line (the record gives no zone or landmark)'),
        {'pair': None, 'arm': 'single', 'rev': 'this checkout (offline, reply from DATA)', 'source': 'factual_score.py',
         'window': FACTUAL_SINGLE, 'expect': case['expect']})

    random.Random(seed).shuffle(items)
    for number, (item, key) in enumerate(items, 1):
        item['id'] = key['item'] = f'R{number:02d}'
    return items


RUBRIC = """## How to review

Each item is one chat window. Times are seconds relative to the trigger (the
line or event marked `<- trigger`). Lines marked `[bot]` are the bot lines the
players saw; anything not shown was not sent. Read each window on its own; the
items are in random order and there is no right number of bot lines.

Answer every question for every item. Use **n/o** (not observable) when the
window does not show enough to judge, for example when no bot spoke.

| # | Question | Answers |
|---|----------|---------|
| Q1 | Should a bot have spoken here at all? | yes / no / either |
| Q2 | Did the bot(s) do the right thing on that? | right / spoke when it shouldn't / silent when it should have spoken / n/o |
| Q3 | Was the right bot speaking, at a sensible time? | yes / wrong speaker / too slow / too fast / n/o |
| Q4 | Factual support: is every specific claim backed by the evidence shown (or common knowledge)? | supported / unsupported claim / wrong / no claims / n/o |
| Q5 | Was the line useful to the players? | 1 (no) to 5 (very) / n/o |
| Q6 | Does it read like a person typing in chat? | 1 (robotic) to 5 (natural) / n/o |
| Q7 | Repetitive (within the window, or stock phrasing)? | no / somewhat / yes / n/o |
| Q8 | Does the bot sound like a distinct character? | yes / generic / n/o |

Free-text notes are welcome. Record answers in `review-responses.csv`.
"""


def render(items):
    out = ['# Chatter review packet', '',
           'Status: **READY FOR REVIEW** (no responses recorded yet).', '',
           'All characters are synthetic test characters on a staging server. The packet holds '
           f'{len(items)} windows.', '', RUBRIC]
    for item in items:
        out += ['', f"## {item['id']}", '',
                f"- Channel: {item['surface']}" + (f"; zone: {item['zone']}" if item['zone'] else ''),
                f"- Bots present: {', '.join(item['bots'])}",
                f"- Players present: {', '.join(item['players']) or 'none named'}",
                f"- Bot line timing: {item['timing']}"]
        if item['evidence']:
            out.append(f"- Game data available to the bot: {item['evidence']}")
        out += ['', '```'] + item['timeline'] + ['```']
        if item['note']:
            out += ['', item['note']]
    return '\n'.join(out) + '\n'


def leaks(text, keys):
    terms = {'130154b', 'bbd41c6', 'd183fba', '5bae5af', '1f635ed', 'gpt', '4o-mini', 'luna', 'baseline',
             'candidate', 'arm', 'revision', 'suppressed', 'superseded', 'expect', 'guard', 'pair'}
    terms |= {k['window'] for k in keys}
    lowered = text.lower()
    return sorted(t for t in terms if re.search(r'(?<![a-z0-9_])' + re.escape(t.lower()) + r'(?![a-z0-9_])', lowered))


def packet_items(text):
    """{item id: body} from a rendered packet."""
    parts = re.split(r'^## (R\d\d)\s*$', text.replace('\r\n', '\n'), flags=re.M)
    return dict(zip(parts[1::2], parts[2::2]))


def validate(text, sheet_ids, key_ids):
    """Each item: one closed window, a trigger, and visible bot lines or explicit silence (not both)."""
    problems = []
    items = packet_items(text)
    if list(items) != list(sheet_ids) or list(items) != list(key_ids):
        problems.append('item ids differ between packet, response sheet and key')
    for item, body in items.items():
        blocks = re.findall(r'```\n(.*?)```', body, flags=re.S)
        bot = any('[bot]' in b for b in blocks)
        silent = 'No bot sent a line in this window.' in body
        if body.count('```') != 2 or len(blocks) != 1:
            problems.append(f'{item}: window not exactly one closed block')
        elif '<- trigger' not in blocks[0]:
            problems.append(f'{item}: no trigger')
        elif bot == silent:
            problems.append(f'{item}: needs visible dialogue or explicit silence')
        if '- Bot line timing:' not in body:
            problems.append(f'{item}: timing line missing')
    return problems


def responses_recorded(path):
    with open(path, newline='', encoding='utf-8') as handle:
        rows = list(csv.reader(handle))
    return any(any(cell.strip() for cell in row[1:]) for row in rows[1:])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--logs', required=True)
    parser.add_argument('--out', required=True)
    parser.add_argument('--seed', type=int, default=1128)
    args = parser.parse_args()
    items = build(args.logs, args.seed)
    keys = [k for _, k in items]
    packet = render([i for i, _ in items])
    found = leaks(packet, keys)
    if found:
        sys.exit(f'packet leaks key terms: {found}')
    problems = validate(packet, [i['id'] for i, _ in items], [k['item'] for k in keys])
    if problems:
        sys.exit(f'packet incomplete: {problems}')
    out = Path(args.out)
    sheet = out / 'reviewer' / 'review-responses.csv'
    if sheet.exists() and responses_recorded(sheet):
        sys.exit(f'{sheet} already holds reviewer answers; refusing to overwrite it')
    (out / 'reviewer').mkdir(parents=True, exist_ok=True)
    (out / 'coordinator').mkdir(parents=True, exist_ok=True)
    (out / 'reviewer' / 'REVIEW-PACKET.md').write_text(packet, encoding='utf-8')
    with open(sheet, 'w', newline='', encoding='utf-8') as handle:
        writer = csv.writer(handle)
        writer.writerow(['item', 'Q1', 'Q2', 'Q3', 'Q4', 'Q5', 'Q6', 'Q7', 'Q8', 'notes'])
        for item, _ in items:
            writer.writerow([item['id']] + [''] * 9)
    (out / 'coordinator' / 'coordinator-key.json').write_text(
        json.dumps({'seed': args.seed, 'items': keys}, indent=1), encoding='utf-8')
    print(f"wrote {len(items)} items; pairs={len({k['pair'] for k in keys if k['pair']})}; leaks=none")


if __name__ == '__main__':
    main()
