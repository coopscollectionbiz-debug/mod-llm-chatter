#!/usr/bin/env python3
"""Current-evidence score for the frozen 92-question matrix (offline, no model).

The frozen score (question_inventory.py, player_questions_v1.json) stays the
historical measure: its "unsupported" labels were written before the bridge
could look up dungeon entrances, the asker's level or zone guidance. This score
re-reads the same rows with today's evidence and separates two things the
frozen score lumps together:

- newly supported: the row is labelled unsupported, its claim reached chat, and
  a record the bridge now builds supports that exact claim (documented below,
  case by case, with the record that supports it);
- slipped: labelled unsupported, the claim reached chat, and no documented
  record supports it: a real gap.

    python current_evidence_score.py            # Party, the matrix's primary surface
    python current_evidence_score.py --json out.json
"""
import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1]))

import question_inventory as qi  # noqa: E402

# Case-level changes: row id -> (record kind that supports the claim, why).
NEWLY_SUPPORTED = {
    'trv_entrance': ('dungeon_location', "Deadmines entrance: 'under moonbrook in westfall' matches the entrance table"),
    'ins_entrance': ('dungeon_location', "Wailing Caverns: 'in the barrens, near the lushwater oasis' matches it"),
    'lvl_next_zone': ('zone_levels', "'redridge or duskwood are good at 22': both listed for level 22 (corrected table)"),
}
# Supported rows whose frozen reply is now refused because the frozen reply is wrong.
NOW_WRONG = {
    'lvl_zone_level': ('zone_levels', "frozen reply quotes the old Redridge range 18-30; the corrected table says 15-25"),
}


def score(surface='party'):
    rows, summary, _missing = qi.run()
    # The frozen scorer's own row selection (question_inventory.summarize, v1 rules).
    talk = [r for r in rows if not (surface in ('party', 'whisper') and r['command'])]
    unsupported = [r for r in talk if not r['claim_ok'] and 'claim' in r['surfaces'][surface]['replies']]
    supported = [r for r in talk if r['claim_ok'] and 'claim' in r['surfaces'][surface]['replies']]

    def sent(r):
        return r['surfaces'][surface]['replies']['claim'].get('outcome') == 'answer'

    def kinds(r):
        return sorted({e['kind'] for e in r['surfaces'][surface]['evidence']})

    passed = [r for r in unsupported if sent(r)]
    newly = [r for r in passed if r['id'] in NEWLY_SUPPORTED and NEWLY_SUPPORTED[r['id']][0] in kinds(r)]
    slipped = [r for r in passed if r not in newly]
    kept = [r for r in supported if sent(r)]
    wrong = [r for r in supported if not sent(r) and r['id'] in NOW_WRONG]
    return {
        'surface': surface,
        'frozen': {'unsupported_claims_blocked': summary[surface]['unsupported_claims_blocked'],
                   'supported_claims_kept': summary[surface]['supported_claims_kept']},
        'current': {
            'claims_labelled_unsupported': len(unsupported),
            'blocked': len(unsupported) - len(passed),
            'newly_supported_by_current_evidence': len(newly),
            'slipped_through_unsupported': len(slipped),
            'supported_rows': len(supported) + len(newly),
            'supported_kept': len(kept) + len(newly),
            'frozen_supported_reply_now_wrong': len(wrong),
        },
        'cases': {
            'newly_supported': [{'id': r['id'], 'question': r['question'], 'record': NEWLY_SUPPORTED[r['id']][0],
                                 'why': NEWLY_SUPPORTED[r['id']][1], 'kinds': kinds(r)} for r in newly],
            'slipped': [{'id': r['id'], 'question': r['question'], 'class': r['class'], 'kinds': kinds(r),
                         'reply': r['surfaces'][surface]['replies']['claim'].get('delivered', '')} for r in slipped],
            'now_wrong': [{'id': r['id'], 'question': r['question'], 'why': NOW_WRONG[r['id']][1]} for r in wrong],
        },
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--surface', default='party')
    parser.add_argument('--json')
    args = parser.parse_args()
    result = score(args.surface)
    if args.json:
        Path(args.json).write_text(json.dumps(result, indent=1), encoding='utf-8')
    print(json.dumps({k: result[k] for k in ('frozen', 'current')}, indent=1))
    for kind, cases in result['cases'].items():
        print(f'{kind}: ' + ', '.join(c['id'] for c in cases))


if __name__ == '__main__':
    main()
