#!/usr/bin/env python3
"""Assemble final prompts for representative call sites with synthetic inputs (free; no model).

For each label: the builder is called as its handler calls it, then the shared
surface layer (chatter_surfaces.apply) and relationship enrichment run as in
call_llm. Reports layer order, length, duplicated profile blocks and upbeat
cue phrases. Writes the assembled prompts to --out (synthetic content only).

Usage: python prompt_inventory.py [--tools <rev>/tools] --out DIR
"""

import argparse
import json
from pathlib import Path
import random
import re
import sys
import tempfile

HERE = Path(__file__).resolve().parent
LAYERS = [('profile', r'PLAYER PROFILE'), ('identity', r'You are \w+, a person playing'),
          ('mode', r'CHAT MODE: NORMAL'), ('traits', r'Your personality:'), ('tone', r'Your tone:'),
          ('twist', r'Creative twist:'), ('event', r'just |Your (party|group|raid)|joined|looted|died'),
          ('rules', r'Rules:'), ('json', r'RESPONSE FORMAT|Respond with ONLY'), ('surface', r'SURFACE \('),
          ('style', r'CHAT STYLE:'), ('rss', r'<rss_data>'), ('variety', r'Recent lines from other bots|recent')]
UPBEAT = re.compile(r"(nice drop|worth mentioning|nice find|celebrat\w*|congratulat\w*|be (proud|excited)|excit\w*|"
                    r"enthusias\w*|cheer\w*|hype|express gratitude|grateful|good luck|welcome them|friendly and helpful|"
                    r"warm and conversational|be supportive|encourag\w*|reassur\w*|this was a big fight|silver lining|"
                    r"agree with something|unsolicited advice|offering reassurance|!\s)", re.I)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--tools', default=str(HERE.parents[1]))
    parser.add_argument('--out', required=True)
    args = parser.parse_args()
    sys.path.insert(0, str(Path(args.tools).resolve()))
    import chatter_personality
    roster = {'aldric': 900001, 'brakka': 900002, 'tamsin': 800001, 'selwyn': 900003, 'jessa': 800003}
    chatter_personality.configure({'LLMChatter.Personality.Path': str(Path(tempfile.mkdtemp()) / 'p.sqlite3')},
                                  lookup=lambda n: roster.get(n.casefold(), 999999))
    import chatter_surfaces
    chatter_surfaces.configure({})
    import chatter_group_prompts as g
    import chatter_group as cg
    import chatter_prompts as cp
    import chatter_raid_prompts as rp
    from chatter_relationships import enrich_prompt
    bot = {'guid': 900001, 'name': 'Aldric', 'class': 'Priest', 'race': 'Human', 'level': 30, 'gender': 'male',
           'role': 'healer', 'zone': 'Westfall', 'zone_id': 40}
    bot2 = {'guid': 900002, 'name': 'Brakka', 'class': 'Warrior', 'race': 'Dwarf', 'level': 30, 'gender': 'female',
            'role': 'tank', 'zone': 'Westfall', 'zone_id': 40}
    tr = ['steady', 'plainspoken', 'dry']
    cases = {
        'precache (state callout)': ('precache', lambda: g.build_precache_state_prompt(bot, tr, 'low_health', 'normal')),
        'group_greeting': ('group_greeting', lambda: g.build_bot_greeting_prompt(bot, tr, 'normal', player_name='Tamsin', group_size=3)),
        'group_welcome': ('group_welcome', lambda: g.build_bot_welcome_prompt(bot, tr, 'Brakka', 'normal')),
        'reaction_loot (blue)': ('reaction_loot', lambda: g.build_loot_reaction_prompt(bot, tr, 'Cruel Barb', 3, 'normal', looter_name='Tamsin')),
        'reaction_kill (trash)': ('reaction_kill', lambda: g.build_kill_reaction_prompt(bot, tr, 'Defias Pillager', False, False, 'normal')),
        'reaction_kill (boss)': ('reaction_kill', lambda: g.build_kill_reaction_prompt(bot, tr, 'Edwin VanCleef', True, False, 'normal')),
        'reaction_death': ('reaction_death', lambda: g.build_death_reaction_prompt(bot, tr, 'Tamsin', 'Defias Pillager', 'normal', is_player_death=True)),
        'reaction_rez': ('reaction_rez', lambda: g.build_resurrect_reaction_prompt(bot, tr, 'normal')),
        'reaction_wipe': ('reaction_wipe', lambda: g.build_wipe_reaction_prompt(bot, tr, 'Mr. Smite', 'normal')),
        'reaction_levelup': ('reaction_levelup', lambda: g.build_levelup_reaction_prompt(bot, tr, 'Tamsin', 30, False, 'normal')),
        'reaction_quest_complete': ('reaction_quest_complete', lambda: g.build_quest_complete_reaction_prompt(bot, tr, 'Tamsin', 'Red Leather Bandanas', 'normal')),
        'reaction_achievement': ('reaction_achievement', lambda: g.build_achievement_reaction_prompt(bot, tr, 'Tamsin', 'Explore Westfall', False, 'normal')),
        'reaction_combat': ('reaction_combat', lambda: g.build_combat_reaction_prompt(bot, tr, 'Defias Overseer', False, 'normal', is_elite=True)),
        'reaction_low_health': ('reaction_low_health', lambda: g.build_low_health_callout_prompt(bot, tr, 'Defias Pillager', 'normal')),
        'group_idle_conv': ('group_idle_conv', lambda: cg.build_idle_conversation_prompt([bot, bot2], {'Aldric': tr, 'Brakka': tr}, 'normal', 'the last pull', members=['Aldric', 'Brakka', 'Tamsin'], player_name='Tamsin')),
        'ambient_statement': ('ambient_statement', lambda: cp.build_plain_statement_prompt(bot, 40, config={}, recent_messages=[], topic='weather')),
        'raid_battle_cry': ('raid_battle_cry', lambda: rp.build_raid_battle_cry_prompt(bot, tr, 'normal', {'boss_name': 'Onyxia'}) if 'build_raid_battle_cry_prompt' in dir(rp) else ''),
    }
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    report = {}
    for title, (label, build) in cases.items():
        random.seed(7)
        try:
            prompt = build()
        except Exception as error:
            report[title] = {'error': f'{type(error).__name__}: {error}'[:200]}
            continue
        prompt = enrich_prompt(chatter_surfaces.apply(prompt, label, {}), label)
        user = getattr(prompt, 'user_prompt', str(prompt))
        system = getattr(prompt, 'system_prompt', '')
        full = user + '\n' + system
        order = sorted(((m.start() if not name.startswith('json') else len(user) + (m.start() if (m := re.search(pattern, system)) else 0)), name)
                       for name, pattern in LAYERS if (m := re.search(pattern, full)))
        cues = sorted({c.group(0).strip().casefold() for c in UPBEAT.finditer(user)})
        profiles = re.findall(r'PLAYER PROFILE \w+ \[guid=(\d+)', full)
        report[title] = {'label': label, 'chars': len(full), 'order': [n for _, n in order], 'upbeat_cues': cues,
                         'profile_blocks': len(profiles), 'distinct_profile_guids': len(set(profiles))}
        (out / f"{label}__{re.sub(r'[^a-z0-9]+', '_', title.casefold())}.txt").write_text(
            '=== USER\n' + user + '\n=== SYSTEM\n' + system, encoding='utf-8')
    (out / 'inventory.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    for title, row in report.items():
        print(f"{title:28} {row.get('chars', '-'):>6} profiles={row.get('profile_blocks')} "
              f"cues={row.get('upbeat_cues', row.get('error'))}")


if __name__ == '__main__':
    main()
