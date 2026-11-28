#!/usr/bin/env python3
"""Tone and personality replay (tone_windows_v1.json) against one revision's prompt builders.

Each window runs once per listed speaker, through that revision's own builder
for the event (kill, loot, level-up, rez, wipe, quest, welcome), the 2.0 reactive
Party reply, the General reply prompt, the Guild single-reply generator or the
ambient statement + RSS context, and that revision's call_llm (surface rules,
unslop, parser). The personality store is configured with a roster lookup, as
in the bridge, so each bot gets its own persisted profile.

Paid; requests are capped and booked in the paid_budget ledger.
Usage: python tone_replay.py --tools <rev>/tools --rev R --split dev|holdout|all --samples 3 --out DIR
       --max-requests N [--model gpt-6-luna]
"""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import random
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
FIXTURE = HERE.parents[1] / 'tests' / 'fixtures' / 'tone_windows_v1.json'


def seed_for(*parts):
    return int(hashlib.sha256('|'.join(map(str, parts)).encode()).hexdigest()[:12], 16)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--tools', required=True)
    parser.add_argument('--rev', required=True)
    parser.add_argument('--model', default='gpt-6-luna')
    parser.add_argument('--split', default='dev', choices=('dev', 'holdout', 'all'))
    parser.add_argument('--samples', type=int, default=3)
    parser.add_argument('--out', required=True)
    parser.add_argument('--max-requests', type=int, default=150)
    parser.add_argument('--only', default='')
    parser.add_argument('--fixture', default='')
    args = parser.parse_args()
    sys.path.insert(0, str(Path(args.tools).resolve()))
    sys.path.append(str(HERE))
    sys.path.append(str(HERE.parent))
    import logging
    logging.basicConfig(level=logging.WARNING)
    import openai
    import paid_budget
    from conversation_replay import Meter
    data = json.loads((Path(args.fixture) if args.fixture else FIXTURE).read_text(encoding='utf-8'))
    speakers = data['speakers']
    key = os.environ['OPENAI_API_KEY']
    config = {'LLMChatter.Provider': 'openai', 'LLMChatter.Model': args.model, 'LLMChatter.OpenAI.ApiKey': key,
              'LLMChatter.Temperature': '0.8', 'LLMChatter.ChatterMode': 'normal', 'LLMChatter.Dialogue.Pipeline': '2',
              'LLMChatter.Surfaces.Enable': '1', 'LLMChatter.Knowledge.Enable': '0', 'LLMChatter.LLM.MaxRetries': '0',
              'LLMChatter.RSS.Enable': '1', 'LLMChatter.Memory.Enable': '0',
              'LLMChatter.Personality.Path': str(Path(tempfile.mkdtemp()) / 'personalities.sqlite3')}
    import chatter_personality
    names = {n.casefold(): s['guid'] for n, s in speakers.items()}
    names.update({'tamsin': 800001, 'jessa': 800003, 'bramwell': 900500})
    chatter_personality.configure(config, lookup=lambda name: names[name.casefold()])
    import chatter_surfaces
    chatter_surfaces.configure(config)
    import chatter_group_prompts as g
    import chatter_rss as rss
    from chatter_llm import call_llm
    from chatter_shared import cleanup_message, parse_single_response, strip_speaker_prefix
    client = openai.OpenAI(api_key=key, timeout=30, max_retries=0)
    batch = f'tone-{args.rev}-{args.split}-{int(time.time())}'
    ledger = paid_budget.Ledger()
    ledger.reserve(batch, args.model, args.max_requests, 4500, 400)
    meter = Meter(client, ledger, batch, args.model, args.max_requests)
    rss._service = rss.RSSService(config, fetcher=lambda *a, **k: (b'', '', {}, 304))

    def bot(name):
        return {**speakers[name], 'name': name, 'zone': 'Westfall', 'zone_id': 40}

    def text_of(response, name):
        if not response:
            return ''
        parsed = parse_single_response(response)
        return cleanup_message(strip_speaker_prefix(parsed.get('message', ''), name),
                               action=parsed.get('action')) or ''

    traits = ['steady', 'plainspoken', 'dry']  # replaced by the profile adapter in normal mode
    windows = [w for w in data['windows'] if (args.split == 'all' or w['split'] == args.split or args.fixture)
               and (not args.only or w['id'] in args.only.split(','))]
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f'{args.rev}-{args.model}-{args.split}{"-" + str(len(windows)) + "w" if args.only else ""}.jsonl'
    with open(path, 'w', encoding='utf-8') as handle:
        for window in windows:
            for name in window['speakers']:
                for sample in range(args.samples):
                    random.seed(seed_for(window['id'], name, sample))
                    b = bot(name)
                    kind = window['kind']
                    text, label = '', kind
                    try:
                        if kind == 'kill':
                            prompt = g.build_kill_reaction_prompt(b, traits, window['creature'], window['boss'], False,
                                                                  'normal', map_id=36)
                            label = 'reaction_kill'
                        elif kind == 'loot':
                            prompt = g.build_loot_reaction_prompt(b, traits, window['item'], window['quality'], 'normal',
                                                                  looter_name=window['looter'])
                            label = 'reaction_loot'
                        elif kind == 'levelup':
                            prompt = g.build_levelup_reaction_prompt(b, traits, window['leveler'], window['level'],
                                                                     False, 'normal')
                            label = 'reaction_levelup'
                        elif kind == 'rez':
                            prompt = g.build_resurrect_reaction_prompt(b, traits, 'normal',
                                                                       chat_history='Tamsin: that pull was a mess')
                            label = 'reaction_rez'
                        elif kind == 'wipe':
                            prompt = g.build_wipe_reaction_prompt(b, traits, window['killer'], 'normal', map_id=36)
                            label = 'reaction_wipe'
                        elif kind == 'quest_complete':
                            prompt = g.build_quest_complete_reaction_prompt(b, traits, window['completer'],
                                                                            window['quest'], 'normal')
                            label = 'reaction_quest_complete'
                        elif kind == 'welcome':
                            prompt = g.build_bot_welcome_prompt(b, traits, window['newcomer'], 'normal',
                                                                members=['Tamsin', name])
                            label = 'group_welcome'
                        elif kind == 'party_reply':
                            from chatter_reply import generate_reactive_reply
                            history = [{'speaker_name': window['asker'], 'speaker_guid': 800001, 'is_bot': False,
                                        'message': window['text']}]
                            result = generate_reactive_reply(
                                client=client, config=config,
                                speaker={k: b[k] for k in ('guid', 'name', 'class', 'race', 'level', 'gender')},
                                channel='party', asker=window['asker'], message=window['text'], transcript=history,
                                audience_note=f"Only your party can read this: {window['asker']}.", live=None,
                                intents=[], deadline=time.monotonic() + 10, label='group_player_msg',
                                allow_fallback=True)
                            text, prompt = result.message or '', None
                        elif kind == 'general_reply':
                            import chatter_general as gen
                            prompt = gen._build_general_response_prompt(
                                name, b['race'], b['class'], b['level'], b['gender'],
                                gen.resolve_player_personality(name, mode='normal', guid=b['guid'])[0],
                                window['asker'], window['text'], 'Westfall', '', 'normal', recent_messages=[],
                                allow_action=False, brief_casual=False)
                            label = 'general_player_msg'
                        elif kind == 'guild_reply':
                            import chatter_guild_player as gp
                            recent = [{'speaker_name': h['who'], 'is_bot': h['who'] in speakers, 'message': h['text'],
                                       'source_kind': 'player'} for h in window['history']]
                            recent.append({'speaker_name': window['asker'], 'is_bot': False, 'message': window['text'],
                                           'source_kind': 'player'})
                            context = gp._format_session_context('', recent, 'normal')
                            participant = {'guid': b['guid'], 'name': name, 'zone_id': 1519, 'map_id': 0,
                                           'speaker': {'class': b['class'], 'race': b['race'], 'level': b['level'],
                                                       'gender': b['gender'], 'traits': traits, 'tone': '',
                                                       'backstory': ''}}
                            messages = gp._generate_single_reply(None, client, config, 0, participant, 'Lanterns',
                                                                 'Alliance', window['asker'], window['text'], context,
                                                                 False, False, False, {'guild_brief_casual': False})
                            text, prompt = ' '.join(m.get('message', '') for m in messages or []), None
                        elif kind == 'rss':
                            from chatter_prompts import build_plain_statement_prompt
                            sys_path_fixture = HERE.parent
                            import rss_fixture_server as fixture
                            raw = fixture.render({'title': window['source'], 'items': [
                                {'title': window['title'], 'summary': window['summary'], 'source': window['source'],
                                 'link': 'https://news.example.org/x', 'age_hours': 3}]}, now=datetime.now(timezone.utc))
                            article = rss.parse_feed('gaming', 'https://feeds.example.org/f.xml', raw)[0]
                            prompt = build_plain_statement_prompt(b, 40, config=config, recent_messages=[],
                                                                  topic=rss.TOPIC_HINT, area_id=40)
                            prompt = rss.attach_context(prompt, (article, [name]), {})
                            label = 'ambient_statement'
                        if prompt is not None:
                            text = text_of(call_llm(client, prompt, config, max_tokens_override=200,
                                                    context=f'tone:{name}', label=label), name)
                    except Exception as error:
                        text = ''
                        print('error', window['id'], name, type(error).__name__, str(error)[:120])
                    row = {'window': window['id'], 'split': window['split'], 'kind': window['kind'], 'speaker': name,
                           'archetype': speakers[name]['archetype'], 'sample': sample, 'rev': args.rev,
                           'model': args.model, 'text': text}
                    handle.write(json.dumps(row, ensure_ascii=False) + '\n')
                    handle.flush()
                    print(f"{window['id']:18} {name:6} s{sample} {text[:110]}", flush=True)
    print(json.dumps({'requests': len(meter.calls), 'budget': ledger.settle(batch)}))
    print('wrote', path)


if __name__ == '__main__':
    main()
