#!/usr/bin/env python3
"""Paired event-reaction tone sample: same bots, same events, one revision per process.

Builds the revision's own party event prompts (achievement, group achievement,
level-up, quest complete, trash kill, boss kill) for three profiles chosen by
archetype (quiet, sociable, sarcastic) and sends them through the revision's
call_llm (normal mode, surfaces on). Scores offline: celebration words,
exclamation marks, addressing by name, length, and how distinct the three
bots sound on the same event.

Paid only with --authorize-paid-requests and OPENAI_API_KEY; the budget ledger
reserves the worst case first (no retries).

    python event_tone_sample.py --tools <rev>/tools --rev gate4 --out <dir> --samples 2 --authorize-paid-requests
"""

import argparse
import json
import os
from pathlib import Path
import re
import sys
import time

HERE = Path(__file__).resolve().parent
CELEBRATE = re.compile(r"\b(?:congrats|congratulations|grats|gz|gratz|well done|great job|nice one|awesome|amazing|"
                       r"proud|woo+|yay|let'?s go|huge|incredible|legend)\b", re.I)


def pick_guids():
    sys.path.insert(0, str(HERE.parents[1]))
    from chatter_personality import generate_profile
    want, found = ('quiet', 'sociable', 'sarcastic'), {}
    for guid in range(910200, 912000):
        a = generate_profile(guid)['archetype']
        if a in want and a not in found:
            found[a] = guid
        if len(found) == 3:
            break
    return found


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--tools', required=True)
    parser.add_argument('--rev', required=True)
    parser.add_argument('--out', required=True)
    parser.add_argument('--samples', type=int, default=2)
    parser.add_argument('--authorize-paid-requests', action='store_true')
    args = parser.parse_args()
    guids = pick_guids()
    sys.path.insert(0, str(Path(args.tools).resolve()))
    for mod in [m for m in sys.modules if m.startswith('chatter_')]:
        del sys.modules[mod]
    import chatter_group_prompts as gp
    import chatter_surfaces
    from chatter_llm import call_llm
    from chatter_shared import parse_single_response
    from chatter_mode import resolve_player_personality
    config = {'LLMChatter.Provider': 'openai', 'LLMChatter.Model': 'gpt-6-luna', 'LLMChatter.LLM.MaxRetries': '0',
              'LLMChatter.OpenAI.ApiKey': os.environ.get('OPENAI_API_KEY', ''), 'LLMChatter.ChatterMode': 'normal'}
    chatter_surfaces.configure(config)
    events = {
        'group_achievement': lambda b, t, tone: gp.build_group_achievement_reaction_prompt(
            b, t, ['Tamsin', 'Orvek', b['name']], 'Deadmines', 'normal', stored_tone=tone),
        'achievement_other': lambda b, t, tone: gp.build_achievement_reaction_prompt(
            b, t, 'Tamsin', 'Level 20', False, 'normal', stored_tone=tone),
        'levelup_other': lambda b, t, tone: gp.build_levelup_reaction_prompt(
            b, t, 'Tamsin', 21, False, 'normal', stored_tone=tone),
        'quest_complete': lambda b, t, tone: gp.build_quest_complete_reaction_prompt(
            b, t, 'Tamsin', 'The Defias Brotherhood', 'normal', stored_tone=tone),
        'trash_kill': lambda b, t, tone: gp.build_kill_reaction_prompt(
            b, t, 'Defias Thug', False, False, 'normal', stored_tone=tone),
        'boss_kill': lambda b, t, tone: gp.build_kill_reaction_prompt(
            b, t, 'Edwin VanCleef', True, False, 'normal', stored_tone=tone),
    }
    plan = [(arch, guid, ev) for arch, guid in guids.items() for ev in events for _ in range(args.samples)]
    paid = args.authorize_paid_requests and bool(os.environ.get('OPENAI_API_KEY'))
    client = ledger = batch = None
    if paid:
        sys.path.insert(0, str(HERE))
        import paid_budget
        from openai import OpenAI
        ledger = paid_budget.Ledger()
        batch = f'audit-event-tone-{args.rev}-{int(time.time())}'
        print(f'reserved ${ledger.reserve(batch, "gpt-6-luna", len(plan), 5000, 300):.4f} for {len(plan)} requests')
        client = OpenAI(api_key=os.environ['OPENAI_API_KEY'], max_retries=0, timeout=20)
    rows = []
    for arch, guid, ev in plan:
        name = {'quiet': 'Merrow', 'sociable': 'Brielle', 'sarcastic': 'Thask'}[arch]
        traits, tone = resolve_player_personality(name, mode='normal', guid=guid)
        bot = {'guid': guid, 'name': name, 'race': 'Human', 'class': 'Warrior', 'level': 20, 'gender': 'male'}
        prompt = events[ev](bot, traits, tone)
        row = {'rev': args.rev, 'archetype': arch, 'event': ev}
        if paid:
            meta = {}
            response = call_llm(client, prompt, config, context='audit-tone', label='reaction_achievement'
                                if 'achievement' in ev else 'reaction_kill', metadata=meta)
            text = parse_single_response(response or '').get('message', '') if response else ''
            ledger.record(batch, 'gpt-6-luna', int(meta.get('tokens_in') or 0), int(meta.get('tokens_out') or 0),
                          int(meta.get('tokens_reasoning') or 0))
            row.update(text=text, celebrate=bool(CELEBRATE.search(text)), bangs=text.count('!'),
                       named=('Tamsin' in text), words=len(text.split()), rejected=meta.get('rejected', ''))
        rows.append(row)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / f'event-tone-{args.rev}.json').write_text(json.dumps(rows, indent=1, ensure_ascii=False), encoding='utf-8')
    if paid:
        print(json.dumps({'budget': ledger.settle(batch)}))
        for arch in guids:
            sub = [r for r in rows if r['archetype'] == arch]
            print(arch, 'celebrate', f"{sum(r['celebrate'] for r in sub)}/{len(sub)}", 'bangs',
                  sum(r['bangs'] for r in sub), 'named', f"{sum(r['named'] for r in sub)}/{len(sub)}",
                  'avg_words', round(sum(r['words'] for r in sub) / max(1, len(sub)), 1))


if __name__ == '__main__':
    main()
