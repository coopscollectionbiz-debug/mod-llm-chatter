"""Summarise or export the Chatter evaluation log (see chatter_evallog.py).

Joins ``gen``, ``verdict``, ``line`` and ``outcome`` records into one record
per generation and prints per-surface numbers: volume, latency, guard and
claim rejections, unslop fixes and drops, AI tells left in queued lines,
delivery rate and drop reasons.

Usage:
  python evallog_report.py <eval dir> [--since 2026-11-01] [--until 2026-11-30]
                           [--surface reactive] [--label reactive_reply]
                           [--export joined.jsonl] [--json]

Reads .jsonl and .jsonl.gz files. Read-only; makes no requests.
"""

import argparse
from collections import Counter, defaultdict
import gzip
import json
from pathlib import Path
import statistics
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))


def read_records(directory, since='', until=''):
    lo = since.replace('-', '')
    hi = until.replace('-', '')
    for path in sorted(Path(directory).glob('chatter-eval-*.jsonl*')):
        day = path.name[len('chatter-eval-'):len('chatter-eval-') + 8]
        if (lo and day < lo) or (hi and day > hi):
            continue
        opener = gzip.open if path.suffix == '.gz' else open
        with opener(path, 'rt', encoding='utf-8') as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    yield json.loads(raw)
                except ValueError:
                    continue  # a line cut short by a crash


def join(records):
    """One dict per generation: the gen record plus 'verdicts', 'lines' (each with 'outcome')."""
    gens, sessions = {}, {}
    verdicts, lines, outcomes = defaultdict(list), defaultdict(list), {}
    orphan_lines = []
    for rec in records:
        kind = rec.get('type')
        if kind == 'session':
            sessions[rec['session']] = rec
        elif kind == 'gen':
            gens[rec['gen_id']] = dict(rec, verdicts=[], lines=[])
        elif kind == 'verdict':
            verdicts[rec.get('gen_id')].append(rec)
        elif kind == 'line':
            (lines[rec['gen_id']] if rec.get('gen_id') else orphan_lines).append(rec)
        elif kind == 'outcome' and rec.get('message_id') is not None:
            outcomes[rec['message_id']] = rec
    for gen_id, gen in gens.items():
        gen['verdicts'] = verdicts.get(gen_id, [])
        for line in lines.get(gen_id, []):
            gen['lines'].append(dict(line, outcome=outcomes.get(line.get('message_id'))))
        gen['settings'] = (sessions.get(gen.get('session')) or {}).get('settings', {})
    for line in orphan_lines:
        line['outcome'] = outcomes.get(line.get('message_id'))
    return list(gens.values()), orphan_lines, sessions


def summarise(gens, orphan_lines=()):
    try:
        from chatter_unslop import tells
    except Exception:  # pragma: no cover - report still works without it
        def tells(_text):
            return []
    by_surface = defaultdict(list)
    for gen in gens:
        by_surface[gen.get('surface') or gen.get('label') or '?'].append(gen)
    out = {}
    for surface, items in sorted(by_surface.items()):
        latency = sorted(g['duration_ms'] for g in items if g.get('duration_ms') is not None)
        lines = [line for g in items for line in g['lines']]
        queued = [line for line in lines if line.get('status') == 'queued']
        resolved = [line for line in queued if line.get('outcome')]
        delivered = [line for line in resolved if line['outcome'].get('delivered')]
        out[surface] = {
            'generations': len(items),
            'failed': sum(1 for g in items if g.get('failed')),
            'guard': dict(Counter(g['guard'] for g in items if g.get('guard'))),
            'claim_rejections': dict(Counter(v.get('rejected') for g in items for v in g['verdicts']
                                             if v.get('rejected'))),
            'fallbacks': sum(1 for g in items for v in g['verdicts'] if v.get('fallback')),
            'lines': len(lines),
            'line_status': dict(Counter(line.get('status') for line in lines)),
            'unslop_fixed': sum(1 for line in lines if line.get('fixes')),
            'ai_tells_in_queued': sum(1 for line in queued
                                      if not line.get('redacted') and tells(line.get('final') or '')),
            'delivered': len(delivered),
            'awaiting_or_unknown': len(queued) - len(resolved),
            'drop_reasons': dict(Counter(line['outcome'].get('drop_reason') for line in resolved
                                         if not line['outcome'].get('delivered'))),
            'delivery_rate': round(len(delivered) / len(resolved), 3) if resolved else None,
            'p50_ms': statistics.median(latency) if latency else None,
            'p95_ms': latency[int(0.95 * (len(latency) - 1))] if latency else None,
            'avg_chars': round(statistics.mean(len(line.get('final') or '') for line in queued), 1)
            if queued else None,
        }
    if orphan_lines:
        out['_unlinked_lines'] = {'lines': len(orphan_lines),
                                  'line_status': dict(Counter(line.get('status') for line in orphan_lines))}
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('directory')
    parser.add_argument('--since', default='')
    parser.add_argument('--until', default='')
    parser.add_argument('--surface', default='')
    parser.add_argument('--label', default='')
    parser.add_argument('--export', default='', help='write one joined JSON record per generation')
    parser.add_argument('--json', action='store_true', help='print the summary as JSON')
    args = parser.parse_args(argv)
    gens, orphans, sessions = join(read_records(args.directory, args.since, args.until))
    if args.surface:
        gens = [g for g in gens if g.get('surface') == args.surface]
    if args.label:
        gens = [g for g in gens if g.get('label') == args.label]
    if args.export:
        with open(args.export, 'w', encoding='utf-8') as fh:
            for gen in gens:
                fh.write(json.dumps(gen, ensure_ascii=False) + '\n')
    summary = summarise(gens, orphans)
    if args.json:
        print(json.dumps({'sessions': len(sessions), 'generations': len(gens), 'surfaces': summary}, indent=2))
        return 0
    print(f'{len(sessions)} bridge session(s), {len(gens)} generation(s)')
    for surface, row in summary.items():
        print(f'\n[{surface}]')
        for key, value in row.items():
            if value not in (None, {}, 0) or key in ('generations', 'lines', 'delivered'):
                print(f'  {key}: {value}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
