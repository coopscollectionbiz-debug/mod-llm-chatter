#!/usr/bin/env python3
"""Targeted prompt A/B: the same synthetic events through one revision's builder.

Run once per arm (``--tools`` = that revision's tools dir); raw responses are
stored so both arms are parsed later by the same (current) parser, isolating
the prompt change. Paid; booked in the paid_budget ledger.

  kind=death : 8 synthetic deaths (4 human, 4 bot) via build_death_reaction_prompt
  kind=idle  : 6 synthetic party idle conversations (2-3 bots) via
               build_idle_conversation_prompt (agreement openings, later lines)
"""

import argparse
import json
import os
from pathlib import Path
import random
import sys
import time

HERE = Path(__file__).resolve().parent

BOTS = {
    'Aldric': ('Priest', 'Human', 30, 'male', 'healer'), 'Brakka': ('Warrior', 'Dwarf', 30, 'female', 'tank'),
    'Selwyn': ('Mage', 'Human', 29, 'male', 'dps'), 'Myrra': ('Hunter', 'Night Elf', 30, 'female', 'dps'),
    'Doghan': ('Rogue', 'Dwarf', 31, 'male', 'dps'),
}
DEATHS = [  # (reactor, dead, killer, human death)
    ('Selwyn', 'Tamsin', 'Defias Pillager', True), ('Brakka', 'Orvek', 'Shadowfang Moonwalker', True),
    ('Aldric', 'Tamsin', 'Mr. Smite', True), ('Myrra', 'Jessa', 'Rhahk\'Zor', True),
    ('Aldric', 'Doghan', 'Defias Miner', False), ('Doghan', 'Selwyn', 'Goblin Woodcarver', False),
    ('Selwyn', 'Brakka', 'Sneed\'s Shredder', False), ('Brakka', 'Myrra', 'Defias Overseer', False),
]
IDLE = [  # (bots, topic)
    (['Aldric', 'Brakka'], 'how the last pull went'), (['Selwyn', 'Myrra'], 'what to do after this dungeon'),
    (['Doghan', 'Aldric', 'Selwyn'], 'the weather in Westfall'), (['Brakka', 'Myrra'], 'professions'),
    (['Myrra', 'Doghan', 'Brakka'], 'a rare spawn someone saw yesterday'), (['Selwyn', 'Aldric'], 'gear upgrades'),
]


def bot(name, guid):
    c, r, lvl, g, role = BOTS[name]
    return {'guid': guid, 'name': name, 'class': c, 'race': r, 'level': lvl, 'gender': g, 'role': role}


def traits(name):
    pool = ['dry', 'steady', 'plainspoken', 'cheerful', 'blunt', 'curious', 'laid-back', 'focused', 'wry']
    return random.Random(f'traits|{name}').sample(pool, 3)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--tools', required=True)
    parser.add_argument('--arm', required=True)
    parser.add_argument('--kind', choices=('death', 'idle'), required=True)
    parser.add_argument('--samples', type=int, default=5)
    parser.add_argument('--model', default='gpt-6-luna')
    parser.add_argument('--out', required=True)
    parser.add_argument('--max-requests', type=int, default=60)
    args = parser.parse_args()
    sys.path.insert(0, str(Path(args.tools).resolve()))
    sys.path.append(str(HERE))
    import openai
    import paid_budget
    import chatter_surfaces
    from chatter_llm import call_llm
    key = os.environ['OPENAI_API_KEY']
    config = {'LLMChatter.Provider': 'openai', 'LLMChatter.Model': args.model, 'LLMChatter.OpenAI.ApiKey': key,
              'LLMChatter.Temperature': '0.8', 'LLMChatter.Surfaces.Enable': '1', 'LLMChatter.Dialogue.Pipeline': '2',
              'LLMChatter.ChatterMode': 'normal', 'LLMChatter.LLM.MaxRetries': '0'}
    chatter_surfaces.configure(config)
    client = openai.OpenAI(api_key=key, max_retries=0, timeout=30)
    usage = []
    original = client.chat.completions.create

    def create(**kwargs):
        if len(usage) >= args.max_requests:
            raise RuntimeError('cap')
        response = original(**kwargs)
        usage.append((response.usage.prompt_tokens, response.usage.completion_tokens))
        ledger.record(batch, args.model, *usage[-1])
        return response
    client.chat.completions.create = create
    ledger = paid_budget.Ledger()
    batch = f'ab-{args.kind}-{args.arm}-{int(time.time())}'
    ledger.reserve(batch, args.model, args.max_requests, 4500, 500)
    rows = []
    if args.kind == 'death':
        import chatter_group_prompts as g
        for sample in range(args.samples):
            for i, (reactor, dead, killer, human) in enumerate(DEATHS):
                random.seed(f'death|{i}|{sample}')
                prompt = g.build_death_reaction_prompt(bot(reactor, 900100 + i), traits(reactor), dead, killer,
                                                       'normal', is_player_death=human)
                raw = call_llm(client, prompt, config, max_tokens_override=60, label='reaction_death')
                rows.append({'arm': args.arm, 'case': i, 'sample': sample, 'dead': dead, 'human': human, 'raw': raw})
    else:
        import chatter_group as cg
        for sample in range(args.samples):
            for i, (names, topic) in enumerate(IDLE):
                random.seed(f'idle|{i}|{sample}')
                bots = [bot(n, 900200 + j) for j, n in enumerate(names)]
                prompt = cg.build_idle_conversation_prompt(bots, {n: traits(n) for n in names}, 'normal', topic,
                                                           members=names + ['Tamsin'], player_name='Tamsin')
                raw = call_llm(client, prompt, config, max_tokens_override=400, label='group_idle_conv')
                rows.append({'arm': args.arm, 'case': i, 'sample': sample, 'bots': names, 'raw': raw})
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf-8')
    print(json.dumps({'arm': args.arm, 'kind': args.kind, 'requests': len(usage),
                      'tokens_in': sum(u[0] for u in usage), 'tokens_out': sum(u[1] for u in usage),
                      'budget': ledger.settle(batch)}))


if __name__ == '__main__':
    main()
