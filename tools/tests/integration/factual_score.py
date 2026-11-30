#!/usr/bin/env python3
"""Score the frozen factual regression cases through the real guard and reply path (offline).

For each case: the candidate reply goes through ``chatter_surfaces.check_reply``
inside a dispatch context carrying the player's line (as in the bridge), and
through ``generate_reactive_reply`` with a stub client returning that reply (the
Party path, a direct question). General is modelled from its handler: a
discarded reply means no line.

Evidence in the fixture is stored as Evidence fields and rendered with
``chatter_evidence.Evidence.render``, the exact DATA line the engine writes
(v1 stored pre-rendered strings and still loads).

Scores, reported separately with counts and denominators so blanket silence
cannot pass. These are REGRESSION results on cases written with the guard, not
a held-out estimate:
  unsupported_blocked   blocked / (unsupported + false_premise + contradicted + mixed cases)
  useful_preserved      answered on Party / (supported + useful_nonspecific + out_of_scope cases)
  supported_retained    answered on Party / supported cases (answers backed by DATA)
  social_preserved      answered on Party / social controls
Usage: python factual_score.py [--cases factual_cases_v2.json] [--tools <rev>/tools]
"""

import argparse
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

HERE = Path(__file__).resolve().parent
FIXTURES = HERE.parents[1] / 'tests' / 'fixtures'
FIXTURE = FIXTURES / 'factual_cases_v2.json'
BLOCK_KINDS = ('unsupported', 'false_premise', 'contradicted', 'mixed')
ALLOW_KINDS = ('supported', 'useful_nonspecific', 'out_of_scope')


def _render(evidence):
    if not evidence or isinstance(evidence, str):
        return evidence or ''
    from chatter_evidence import Evidence
    return Evidence(kind=evidence['kind'], source='server_data', status=evidence['status'], facts=evidence['facts'],
                    audience='public', note=evidence.get('note', '')).render()


def score(tools=None, cases=None):
    sys.path.insert(0, str(Path(tools).resolve()) if tools else str(HERE.parents[1]))
    import chatter_dialogue
    import chatter_surfaces
    from chatter_reply import generate_reactive_reply
    from chatter_shared import PromptParts
    import chatter_lifecycle
    import chatter_unslop
    data = json.loads(Path(cases or FIXTURE).read_text(encoding='utf-8'))
    # configure() sets module globals other code reads (the voice line, unslop,
    # lifecycle registry); restore them so the scorer leaves no trace in-process.
    saved = (chatter_surfaces._enabled, dict(chatter_surfaces._stats), chatter_lifecycle._registry,
             chatter_unslop._enabled, chatter_unslop._reject_soft)
    config = {'LLMChatter.Provider': 'openai', 'LLMChatter.Model': 'gpt-6-luna', 'LLMChatter.OpenAI.ApiKey': 'x',
              'LLMChatter.Knowledge.Enable': '0', 'LLMChatter.LLM.MaxRetries': '0'}
    chatter_surfaces.configure(config)
    speaker = {'guid': 910006, 'name': 'Vessa', 'class': 'Mage', 'race': 'Gnome', 'level': 30, 'gender': 'female'}
    original_build = chatter_dialogue.build_reply_prompt
    rows = []
    try:
        for case in data['cases']:
            evidence = _render(data['evidence'].get(case.get('evidence', ''), ''))

            def build(*args, _evidence=evidence, **kwargs):
                # DATA as the knowledge engine would render it (the engine is offline here).
                prompt, used = original_build(*args, **kwargs)
                if _evidence:
                    prompt = PromptParts(prompt.user_prompt + '\nDATA:\n' + _evidence, prompt.system_prompt)
                return prompt, used
            chatter_dialogue.build_reply_prompt = build
            event = {'event_type': 'bot_group_player_msg',
                     'extra_data': {'player_message': case['player'], 'group_id': 1}}
            client = MagicMock()
            reply = SimpleNamespace(content=json.dumps({'message': case['reply']}), tool_calls=None, refusal=None)
            client.chat.completions.create.return_value = SimpleNamespace(
                choices=[SimpleNamespace(message=reply, finish_reason='stop')], usage=None)
            metadata = {}
            with chatter_surfaces.dispatch_context(None, event):
                result = generate_reactive_reply(
                    client=client, config=config, speaker=speaker, channel='party', asker='Tamsin',
                    message=case['player'], transcript=(), audience_note='Only your party can read this.',
                    live=None, intents=[], deadline=None, label='group_player_msg', allow_fallback=True,
                    metadata=metadata)
            reason = metadata.get('rejected', '')
            guard = 'block' if reason else 'allow'
            if not result.message:
                party = 'silence'
            elif result.fallback:
                party = 'uncertainty'
            else:
                party = 'answer'
            general = 'silence' if reason else 'answer'   # General discards and stays quiet
            rows.append({'id': case['id'], 'category': case['category'], 'kind': case['kind'], 'reason': reason,
                         'observed': {'guard': guard, 'party': party, 'general': general},
                         'expect': case['expect'], 'party_text': result.message or ''})
    finally:
        chatter_dialogue.build_reply_prompt = original_build
        (chatter_surfaces._enabled, stats, chatter_lifecycle._registry,
         chatter_unslop._enabled, chatter_unslop._reject_soft) = saved
        chatter_surfaces._stats.clear()
        chatter_surfaces._stats.update(stats)
    def ratio(subset, test):
        return {'count': sum(1 for r in subset if test(r)), 'of': len(subset)}
    must_block = [r for r in rows if r['kind'] in BLOCK_KINDS]
    must_allow = [r for r in rows if r['kind'] in ALLOW_KINDS]
    supported = [r for r in rows if r['kind'] == 'supported']
    social = [r for r in rows if r['kind'] == 'social']
    answered = lambda r: r['observed']['party'] == 'answer'
    summary = {
        'label': f"regression results ({data.get('version', '?')}; cases written with the guard, not held out)",
        'unsupported_blocked': ratio(must_block, lambda r: r['observed']['guard'] == 'block'),
        'useful_preserved': ratio(must_allow, answered),
        'supported_retained': ratio(supported, answered),
        'social_preserved': ratio(social, answered),
        'matches_expectation': ratio(rows, lambda r: r['observed'] == r['expect']),
        'by_kind': {k: ratio([r for r in rows if r['kind'] == k], lambda r: r['observed'] == r['expect'])
                    for k in sorted({r['kind'] for r in rows})},
    }
    return rows, summary


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--tools', default='')
    parser.add_argument('--cases', default='')
    args = parser.parse_args()
    rows, summary = score(args.tools or None, args.cases or None)
    print(f"{'case':30}{'kind':20}{'expected guard/party/general':32}{'observed':32}reason")
    for r in rows:
        e, o = r['expect'], r['observed']
        mark = '' if e == o else '  <-- MISMATCH'
        print(f"{r['id'][:30]:30}{r['kind']:20}{e['guard'] + '/' + e['party'] + '/' + e['general']:32}"
              f"{o['guard'] + '/' + o['party'] + '/' + o['general']:32}{r['reason']}{mark}")
    print(json.dumps(summary))


if __name__ == '__main__':
    main()
