#!/usr/bin/env python3
"""General-channel and RSS window replay against one revision (see general_windows_v1.json).

Per revision it runs that revision's own code:
- chatter_social.decide_general, chatter_general._select_primary_bot (addressee
  analysis and the conversation roll), willing_to_speak, the optional-casual roll,
  _build_general_response_prompt + call_llm (player turns);
- the chatter_surfaces lifecycle gate for ambient requests, the ambient human-activity
  gate when the revision has one, build_plain_statement_prompt + chatter_rss.attach_context
  (ambient statements, with the frozen feed item when the window has one).
C++ behaviour is modelled from the revision's src: event creation (ReactionChance /
QuestionChance / Cooldown, seeded), reply expiry, delivery supersession, the ambient
busy-channel drop when implemented, and who can see the line (zone, team, exact
General channel name in the server's default locale).

Usage: python general_replay.py --tools <rev>/tools --src <rev>/src --rev R --model M --split dev|holdout|all
       --samples 3 --out DIR [--authorize-paid-requests --max-requests N --batch NAME]
"""

import argparse
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import random
import sys
import time

HERE = Path(__file__).resolve().parent
FIXTURE = HERE.parents[1] / 'tests' / 'fixtures' / 'general_windows_v1.json'
ROSTER = HERE.parents[1] / 'tests' / 'fixtures' / 'conversation_windows_v1.json'
BASE_TIME = datetime(2026, 11, 28, 20, 0, 0)
GENERAL_PICKUP = 2.0 + 5.0   # bridge pickup + GeneralChat.ReactDelay
AMBIENT_PICKUP = 2.0
EXTRA_BOTS = {'Kessa': {'guid': 900016, 'class': 'Paladin', 'race': 'Human', 'level': 20, 'gender': 'female',
                        'role': 'healer'}}
TEAM = {'Human': 'Alliance', 'Dwarf': 'Alliance', 'Night Elf': 'Alliance', 'Gnome': 'Alliance'}


def seed_for(*parts):
    return int(hashlib.sha256('|'.join(map(str, parts)).encode()).hexdigest()[:12], 16)


class Run:
    def __init__(self, args):
        self.args = args
        data = json.loads(FIXTURE.read_text(encoding='utf-8'))
        self.data = data
        roster = json.loads(ROSTER.read_text(encoding='utf-8'))['roster']
        self.bots = {**roster['bots'], **EXTRA_BOTS}
        self.humans = {**roster['humans'], 'Grukk': {'guid': 800010}, 'Hanne': {'guid': 800011},
                       'Lise': {'guid': 800012}}
        src = ''.join((Path(args.src) / n).read_text(encoding='utf-8', errors='replace')
                      for n in ('LLMChatterDelivery.cpp', 'LLMChatterShared.cpp', 'LLMChatterPlayer.cpp')
                      if (Path(args.src) / n).exists())
        self.cpp_supersede = 'superseded_by_human' in src
        self.cpp_ambient_busy = 'general_ambient_audience_busy' in src
        self.live = bool(args.authorize_paid_requests and os.environ.get('OPENAI_API_KEY'))
        self.config = {
            'LLMChatter.Provider': 'openai', 'LLMChatter.Model': args.model,
            'LLMChatter.OpenAI.ApiKey': os.environ.get('OPENAI_API_KEY', ''),
            'LLMChatter.ChatterMode': 'normal', 'LLMChatter.Dialogue.Pipeline': '2',
            'LLMChatter.Surfaces.Enable': '1', 'LLMChatter.Knowledge.Enable': '0',
            'LLMChatter.Temperature': '0.8', 'LLMChatter.LLM.MaxRetries': '0', 'LLMChatter.Memory.Enable': '0',
            'LLMChatter.RSS.Enable': '1', 'LLMChatter.RSS.TopicChance': '100',
            **data['config']}
        self.client = self.meter = None
        if self.live:
            import openai
            import paid_budget
            from conversation_replay import Meter
            self.client = openai.OpenAI(api_key=os.environ['OPENAI_API_KEY'], timeout=20, max_retries=0)
            self.meter = Meter(self.client, paid_budget.Ledger(), args.batch, args.model, args.max_requests)
        import chatter_surfaces
        chatter_surfaces.configure(self.config)
        if os.environ.get('REPLAY_PERSONALITY_STORE'):
            # Configured as in the bridge: willing_to_speak applies talkativeness/initiation.
            import tempfile
            import chatter_personality
            chatter_personality.configure({'LLMChatter.Personality.Path': str(Path(tempfile.mkdtemp()) / 'p.sqlite3')})

    # -- helpers ---------------------------------------------------------------
    def bot(self, name):
        return {**self.bots[name], 'name': name, 'zone': 'Westfall', 'zone_id': 40}

    def guid(self, who):
        return (self.bots.get(who) or self.humans[who])['guid']

    def rows(self, window, include_probe=True):
        lines = list(window.get('history', []))
        if include_probe and window.get('probe'):
            lines.append(window['probe'])
        return [{'t': l['t'], 'speaker_name': l['who'], 'speaker_guid': self.guid(l['who']),
                 'is_bot': l['who'] in self.bots, 'message': l['text'],
                 'created_at': BASE_TIME + timedelta(seconds=l['t'])} for l in lines]

    def receivers(self, bot_name):
        team = TEAM.get(self.bots[bot_name]['race'], 'Horde')
        channel = 'General - Westfall'  # bot's zone channel, server default locale enUS
        return [a['name'] for a in self.data['audience']
                if a['zone'] == 'Westfall' and a['team'] == team and a['channel'] == channel]

    def event_created(self, window, line, last_event_t):
        """C++ HandleGeneralChat: cooldown, then ReactionChance / QuestionChance."""
        cooldown = float(self.config['LLMChatter.GeneralChat.Cooldown'])
        if last_event_t is not None and line['t'] - last_event_t < cooldown:
            return False, 'cpp_cooldown'
        chance = int(self.config['LLMChatter.GeneralChat.QuestionChance' if line['text'].rstrip().endswith('?')
                                 else 'LLMChatter.GeneralChat.ReactionChance'])
        roll = random.Random(seed_for(window['id'], self.sample, line['t'], line['text'])).randint(1, 100)
        return (roll <= chance), ('event' if roll <= chance else 'cpp_reaction_chance')

    def article(self):
        import chatter_rss as rss
        sys.path.insert(0, str(HERE.parent))
        import rss_fixture_server as fixture
        item = self.data['rss_item']
        raw = fixture.render({'title': 'Realm News', 'items': [item]},
                             now=datetime.fromtimestamp(time.time()).astimezone())
        return rss.parse_feed('gaming', 'https://feeds.realm-news.example/wow.xml', raw)[0]

    def line_from(self, response, speaker):
        from chatter_shared import cleanup_message, parse_single_response, strip_speaker_prefix
        if not response:
            return ''
        parsed = parse_single_response(response)
        return cleanup_message(strip_speaker_prefix(parsed.get('message', ''), speaker),
                               action=parsed.get('action')) or ''

    # -- player turn ------------------------------------------------------------
    def reply(self, window, outcome, life):
        import chatter_general as gen
        import chatter_social
        from chatter_shared import should_reply_to_optional_casual
        probe = window['probe']
        last = None
        for row in window.get('history', []):  # earlier human lines may already have used the cooldown
            created, _ = self.event_created(window, row, last)
            if created:
                last = row['t']
                life.note_player('general:40')
        created, reason = self.event_created(window, probe, last)
        if not created:
            outcome['suppressed'].append({'stage': 'cpp_ingress', 'reason': reason})
            return
        life.note_player('general:40')
        hist = self.rows(window)
        social = chatter_social.decide_general(probe['text'], hist, self.guid(probe['who']))
        if not social.respond:
            outcome['suppressed'].append({'stage': 'decision', 'reason': social.reason})
            return
        if not self.live:
            outcome['content_skipped'] = True
            return
        names = list(window['bots'])
        guids = [self.bots[n]['guid'] for n in names]
        original = gen._get_bot_info
        gen._get_bot_info = lambda db, guid: next(
            ({'name': n, 'class': 0, 'race': 0, 'level': self.bots[n]['level'], 'gender': 0}
             for n in names if self.bots[n]['guid'] == int(guid)), None)
        try:
            mode = gen.get_chatter_mode(self.config)
            chat_hist = gen._format_general_history(hist)
            primary = gen._select_primary_bot(None, self.client, self.config, guids, names, probe['who'],
                                              probe['text'], mode, chat_hist=chat_hist)
        finally:
            gen._get_bot_info = original
        if not primary:
            outcome['suppressed'].append({'stage': 'decision', 'reason': 'no_primary'})
            return
        speaker = primary['bot1_name']
        bot = self.bot(speaker)
        import inspect
        question_counts = "or '?' in player_message" in inspect.getsource(gen.process_general_player_msg_event)
        if not gen.willing_to_speak(speaker, bot['guid'], mode,
                                    directly_addressed=(speaker.casefold() in probe['text'].casefold()
                                                        or (question_counts and '?' in probe['text']))):
            outcome['suppressed'].append({'stage': 'decision', 'reason': 'unwilling'})
            return
        if not should_reply_to_optional_casual(self.config, {'brief_casual': primary['brief_casual'],
                                                             'reply_optional': primary['reply_optional']}):
            outcome['suppressed'].append({'stage': 'decision', 'reason': 'optional_casual_rng'})
            return
        traits = gen.resolve_player_personality(speaker, mode=mode, guid=bot['guid'])[0]
        prompt = gen._build_general_response_prompt(
            speaker, bot['race'], bot['class'], bot['level'], bot['gender'], traits, probe['who'], probe['text'],
            'Westfall', chat_hist, mode, recent_messages=[], allow_action=False,
            brief_casual=bool(primary['brief_casual']))
        from chatter_llm import call_llm
        started = time.monotonic()
        text = self.line_from(call_llm(self.client, prompt, self.config, max_tokens_override=200,
                                       context=f'gen-msg:{speaker}', label='general_player_msg'), speaker)
        model_s = time.monotonic() - started
        if not text:
            outcome['suppressed'].append({'stage': 'generation', 'reason': 'empty'})
            return
        send = GENERAL_PICKUP + model_s + 4.5
        later = [l for l in window.get('later', [])]
        if self.cpp_supersede and any(l['t'] < send for l in later):
            outcome['suppressed'].append({'stage': 'delivery', 'reason': 'superseded_by_human', 'speaker': speaker,
                                          'text': text, 't': round(send, 2)})
            return
        outcome['lines'].append({'t': round(send, 2), 'bot': speaker, 'text': text, 'kind': 'reply',
                                 'receivers': self.receivers(speaker),
                                 'after_human_answer': any(l['t'] < send for l in later)})
        if primary['is_conversation']:
            others = [n for n in names if n != speaker]
            count = 1
            if random.randint(1, 100) <= int(self.config['LLMChatter.GeneralChat.ExtendedConversationChance']):
                count += random.randint(1, int(self.config['LLMChatter.GeneralChat.ExtendedMaxMessages']) - 2)
            for index in range(count):
                name = others[index % len(others)] if index % 2 == 0 else speaker
                outcome['lines'].append({'t': round(send + 6.0 * (index + 1), 2), 'bot': name, 'text': None,
                                         'kind': 'conversation_followup', 'receivers': self.receivers(name)})

    # -- ambient request ---------------------------------------------------------
    def ambient(self, window, outcome, life, spec):
        import chatter_ambient as amb
        import chatter_rss as rss
        clock_t = spec['t']
        humans = [r for r in self.rows(window) if not r['is_bot']]
        gate = getattr(amb, 'general_humans_active', None)
        ok, reason = life.admit_initiation('general:40', conversation=spec['conversation'], talkativeness=50)
        if not ok:
            outcome['suppressed'].append({'stage': 'lifecycle', 'reason': reason, 'kind': 'ambient',
                                          'rss_consumed': False})
            return
        if gate is not None:
            recent = [{'created_at': r['created_at'], 'is_bot': False} for r in humans]
            busy = gate(recent, BASE_TIME + timedelta(seconds=clock_t), self.config)
            if busy:
                outcome['suppressed'].append({'stage': 'ambient_gate', 'reason': busy, 'kind': 'ambient',
                                              'rss_consumed': False})
                return
        speaker = window['bots'][0]
        bot = self.bot(speaker)
        selection = None
        if spec['rss']:
            rss._service = rss.RSSService(self.config, fetcher=lambda *a, **k: (b'', '', {}, 304))
            selection = (self.article(), [speaker])
            outcome['rss_reserved'] = True  # select_topic reserves the article before generation
        if not self.live:
            outcome['content_skipped'] = True
            text = None
        else:
            from chatter_prompts import build_plain_statement_prompt
            from chatter_rss import TOPIC_HINT
            from chatter_constants import GENERAL_CHAT_TOPICS
            topic = TOPIC_HINT if selection else random.choice(GENERAL_CHAT_TOPICS)
            prompt = build_plain_statement_prompt(bot, 40, config=self.config, recent_messages=[], topic=topic,
                                                  area_id=40)
            meta = {}
            prompt = rss.attach_context(prompt, selection, meta)
            from chatter_llm import call_llm
            started = time.monotonic()
            text = self.line_from(call_llm(self.client, prompt, self.config, context=f'ambient:{speaker}',
                                           label='ambient_statement', metadata=meta), speaker)
            if not text:
                outcome['suppressed'].append({'stage': 'generation', 'reason': 'empty', 'kind': 'ambient'})
                return
        send = clock_t + AMBIENT_PICKUP + 1.5
        human_times = [r['t'] for r in humans] + [l['t'] for l in window.get('later', [])]
        if window.get('probe'):
            human_times.append(window['probe']['t'])
        recent_human = [t for t in human_times if t <= send and send - t <= 60]
        if self.cpp_ambient_busy and recent_human:
            outcome['suppressed'].append({'stage': 'delivery', 'reason': 'general_ambient_audience_busy',
                                          'kind': 'ambient', 'text': text, 'rss_consumed': bool(selection)})
            return
        outcome['lines'].append({'t': round(send, 2), 'bot': speaker, 'text': text, 'kind': 'ambient',
                                 'rss': bool(selection), 'receivers': self.receivers(speaker)})
        if spec['conversation']:
            outcome['lines'].append({'t': round(send + 6, 2), 'bot': window['bots'][1], 'text': None,
                                     'kind': 'ambient_conversation', 'receivers': self.receivers(window['bots'][1])})

    def run(self, window, sample):
        import chatter_lifecycle
        self.sample = sample
        random.seed(seed_for(window['id'], sample))
        clock = [0.0]
        life = chatter_lifecycle.Lifecycle(clock=lambda: clock[0] + 1000.0)
        outcome = {'window': window['id'], 'split': window['split'], 'surface': 'general', 'case': window['case'],
                   'sample': sample, 'rev': self.args.rev, 'model': self.args.model, 'lines': [], 'suppressed': []}
        if self.meter:
            self.meter.window_calls = []
        try:
            if window['kind'] == 'general_ambient':
                # Human lines that became events told the lifecycle a player spoke.
                last = None
                for row in window.get('history', []):
                    clock[0] = row['t']
                    created, _ = self.event_created(window, row, last)
                    if created:
                        last = row['t']
                        life.note_player('general:40')
                clock[0] = window['ambient']['t']
                self.ambient(window, outcome, life, window['ambient'])
            elif window['kind'] == 'general_burst':
                clock[0] = 0
                self.reply(window, outcome, life)
                clock[0] = window['ambient']['t']
                self.ambient(window, outcome, life, window['ambient'])
            else:
                self.reply(window, outcome, life)
        except Exception as error:
            outcome['error'] = f'{type(error).__name__}: {error}'[:300]
        if self.meter:
            outcome['calls'] = list(self.meter.window_calls)
        return outcome


def main():
    parser = argparse.ArgumentParser()
    for name in ('--tools', '--src', '--rev', '--out'):
        parser.add_argument(name, required=True)
    parser.add_argument('--model', default='gpt-6-luna')
    parser.add_argument('--split', default='dev', choices=('dev', 'holdout', 'all'))
    parser.add_argument('--samples', type=int, default=3)
    parser.add_argument('--authorize-paid-requests', action='store_true')
    parser.add_argument('--max-requests', type=int, default=0)
    parser.add_argument('--batch', default='')
    args = parser.parse_args()
    sys.path.insert(0, str(Path(args.tools).resolve()))
    sys.path.append(str(HERE))
    import logging
    logging.basicConfig(level=logging.WARNING)
    if args.authorize_paid_requests:
        import paid_budget
        args.batch = args.batch or f'general-{args.rev}-{args.model}-{args.split}-{int(time.time())}'
        print(f"reserved ${paid_budget.Ledger().reserve(args.batch, args.model, args.max_requests, 4500, 400):.4f}")
    run = Run(args)
    windows = [w for w in run.data['windows'] if args.split == 'all' or w['split'] == args.split]
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f'{args.rev}-{args.model}-{args.split}.jsonl'
    with open(path, 'w', encoding='utf-8') as handle:
        for window in windows:
            for sample in range(args.samples):
                outcome = run.run(window, sample)
                handle.write(json.dumps(outcome, ensure_ascii=False, default=str) + '\n')
                print(f"{window['id']:28} s{sample} lines={[(l['kind'], l['bot']) for l in outcome['lines']]} "
                      f"supp={[s['reason'] for s in outcome['suppressed']]} {outcome.get('error', '')}", flush=True)
    if args.authorize_paid_requests:
        import paid_budget
        print(json.dumps({'requests': len(run.meter.calls), 'budget': paid_budget.Ledger().settle(args.batch)}))
    print('wrote', path)


if __name__ == '__main__':
    main()
