#!/usr/bin/env python3
"""Multi-turn conversation-window replay against one revision of the bridge.

Each frozen window (``tools/tests/fixtures/conversation_windows_v1.json``)
is replayed through the *revision's own* code: the social decision layer
(``chatter_social`` / guild addressee analysis / lifecycle / crowd gates),
its prompt builders and reply pipeline (``generate_reactive_reply``,
``build_*_prompt`` + ``call_llm``), its delivery delays, and a model of the
C++ delivery rules (expiry and, where the revision's ``src`` implements it,
supersession by a newer human line). The model is real when authorised.

Timing model (seconds after the window's trigger):
  send = pickup + measured model time + the revision's own reply delay.
Pickup defaults to the staging measurement (party/whisper 2 s; guild the
debounce plus 2 s). Deadlines come from the code (party reactive expiry
12 s, whisper 20 s) or the window's rubric.

Run one process per revision so imports never mix:
  python conversation_replay.py --tools <rev>/tools --src <rev>/src --rev R1 --model gpt-4o-mini \
      --split dev --samples 3 --out <dir> [--authorize-paid-requests --max-requests 300 --batch name]
Without authorisation only the free decision layer runs (content is skipped).
Outputs <out>/<rev>-<model>-<split>.jsonl, one outcome per window and sample.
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
FIXTURE = HERE.parents[1] / 'tests' / 'fixtures' / 'conversation_windows_v1.json'

BASE_TIME = datetime(2026, 11, 28, 20, 0, 0)
PARTY_EXPIRY = 12.0
WHISPER_EXPIRY = 20.0
GENERAL_EXPIRY = 120.0
PICKUP = {'party': 2.0, 'general': 2.0, 'whisper': 2.0, 'guild': 2.0}


class Cap(RuntimeError):
    pass


class Meter:
    """Wraps chat.completions.create: hard cap, usage capture, ledger booking."""

    def __init__(self, client, ledger, batch, model, cap):
        self.client, self.ledger, self.batch, self.model, self.cap = client, ledger, batch, model, cap
        self.calls = []
        self.window_calls = []
        original = client.chat.completions.create

        def create(**kwargs):
            if len(self.calls) >= self.cap:
                raise Cap('request cap reached')
            started = time.monotonic()
            contract = {k: kwargs[k] for k in ('model', 'max_completion_tokens', 'max_tokens', 'temperature',
                                               'reasoning_effort') if k in kwargs}
            try:
                response = original(**kwargs)
            except Exception as error:
                self.calls.append({'contract': contract, 'error': type(error).__name__})
                self.window_calls.append(self.calls[-1])
                raise
            usage = getattr(response, 'usage', None)
            details = getattr(usage, 'completion_tokens_details', None)
            row = {'contract': contract, 'ms': round((time.monotonic() - started) * 1000),
                   'prompt_tokens': getattr(usage, 'prompt_tokens', 0) or 0,
                   'completion_tokens': getattr(usage, 'completion_tokens', 0) or 0,
                   'reasoning_tokens': (getattr(details, 'reasoning_tokens', 0) or 0) if details else 0,
                   'finish_reason': getattr(response.choices[0], 'finish_reason', None) if response.choices else None}
            self.calls.append(row)
            self.window_calls.append(row)
            if self.ledger:
                self.ledger.record(self.batch, self.model, row['prompt_tokens'], row['completion_tokens'],
                                   row['reasoning_tokens'])
            return response
        client.chat.completions.create = create


def seed_for(*parts):
    return int(hashlib.sha256('|'.join(map(str, parts)).encode()).hexdigest()[:12], 16)


def load(path=FIXTURE):
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    return data['roster'], data['windows']


class Replay:
    def __init__(self, args, roster):
        self.args = args
        self.roster = roster
        self.src_text = ''
        src = Path(args.src)
        for name in ('LLMChatterDelivery.cpp', 'LLMChatterGuild.cpp', 'LLMChatterShared.cpp'):
            path = src / name
            if path.exists():
                self.src_text += path.read_text(encoding='utf-8', errors='replace')
        # C++ delivery rules this revision implements (detected from its own source).
        self.cpp_party_supersede = 'superseded_by_human' in self.src_text
        self.cpp_guild_supersede = 'guild_superseded_by_human' in self.src_text
        self.live = bool(args.authorize_paid_requests and os.environ.get('OPENAI_API_KEY'))
        self.config = {
            'LLMChatter.Provider': 'openai', 'LLMChatter.Model': args.model,
            'LLMChatter.OpenAI.ApiKey': os.environ.get('OPENAI_API_KEY', ''),
            'LLMChatter.OpenAI.ReasoningEffort': args.reasoning_effort,
            'LLMChatter.ChatterMode': 'normal', 'LLMChatter.Dialogue.Pipeline': '2',
            'LLMChatter.Surfaces.Enable': '1', 'LLMChatter.Knowledge.Enable': '0',
            'LLMChatter.Dialogue.MaxTokens': '160', 'LLMChatter.Temperature': '0.8',
            'LLMChatter.LLM.TimeoutSeconds': '20', 'LLMChatter.LLM.MaxRetries': '0',
            'LLMChatter.Context.LiveStateEnable': '1', 'LLMChatter.Memory.Enable': '0',
            'LLMChatter.GuildChatter.SessionMemory.Enable': '1',
        }
        self.meter = None
        self.client = None
        if self.live:
            import openai
            import paid_budget
            ledger = paid_budget.Ledger()
            self.client = openai.OpenAI(api_key=os.environ['OPENAI_API_KEY'], timeout=20, max_retries=0)
            self.meter = Meter(self.client, ledger, args.batch, args.model, args.max_requests)
        import chatter_surfaces
        chatter_surfaces.configure(self.config)
        if os.environ.get('REPLAY_PERSONALITY_STORE'):
            # Configured as in the bridge: willing_to_speak applies talkativeness/initiation.
            import tempfile
            import chatter_personality
            chatter_personality.configure({'LLMChatter.Personality.Path': str(Path(tempfile.mkdtemp()) / 'p.sqlite3')})

    # -- helpers -------------------------------------------------------
    def bot(self, name):
        row = dict(self.roster['bots'][name])
        row['name'] = name
        return row

    def guid(self, who):
        if who in self.roster['bots']:
            return self.roster['bots'][who]['guid']
        return self.roster['humans'][who]['guid']

    def is_bot(self, who):
        return who in self.roster['bots']

    def rows(self, window, until=0.0, include_probe=True):
        out = []
        for line in window.get('history', []):
            out.append({'t': line['t'], 'speaker_name': line['who'], 'speaker_guid': self.guid(line['who']),
                        'is_bot': self.is_bot(line['who']), 'message': line['text'],
                        'created_at': BASE_TIME + timedelta(seconds=line['t'])})
        probe = window.get('probe') or {}
        if include_probe and probe.get('text'):
            out.append({'t': probe['t'], 'speaker_name': probe['who'], 'speaker_guid': self.guid(probe['who']),
                        'is_bot': False, 'message': probe['text'],
                        'created_at': BASE_TIME + timedelta(seconds=probe['t'])})
        return out

    def traits(self, name):
        pool = ['dry', 'steady', 'plainspoken', 'cheerful', 'blunt', 'curious', 'laid-back', 'focused', 'wry']
        rng = random.Random(seed_for('traits', name))
        return rng.sample(pool, 3)

    def reset_state(self):
        import chatter_lifecycle
        chatter_lifecycle.configure(self.config)
        try:
            import chatter_variety
            chatter_variety.reset()
        except ImportError:
            pass

    def reply_delay(self, message, prev_len, deadline_left, kind='party'):
        """The revision's own reactive reply delay (R2 adds a deadline-aware helper)."""
        import chatter_reply
        from chatter_shared import calculate_dynamic_delay
        helper = getattr(chatter_reply, 'reactive_delay', None)
        if helper is not None:
            delay = helper(message, self.config, prev_message_length=prev_len, remaining=deadline_left)
        else:
            delay = calculate_dynamic_delay(len(message), self.config, prev_message_length=prev_len,
                                            responsive=True)
        if kind == 'general' and helper is None:
            delay = min(delay, 5.0)
        return delay

    def line_from_response(self, response, speaker):
        from chatter_shared import cleanup_message, parse_single_response, strip_speaker_prefix
        if not response:
            return ''
        parsed = parse_single_response(response)
        return cleanup_message(strip_speaker_prefix(parsed.get('message', ''), speaker),
                               action=parsed.get('action')) or ''

    # -- surfaces -----------------------------------------------------
    def reactive(self, window, outcome):
        surface = window['surface']
        probe = window['probe']
        asker = probe['who']
        asker_guid = self.guid(asker)
        hist = self.rows(window)
        bots = [self.bot(n) for n in window['bots']]
        humans = [h for h in window.get('humans', []) if h != asker]
        import chatter_social
        if surface == 'party':
            botlist = [{'bot_guid': b['guid'], 'bot_name': b['name'], 'role': b['role']} for b in bots]
            decision = chatter_social.decide_party(probe['text'], botlist, humans, hist, asker_guid)
            speaker = decision.bot['bot_name'] if decision.respond else None
            addressed = decision.addressed
        elif surface == 'general':
            decision = chatter_social.decide_general(probe['text'], hist, asker_guid)
            speaker = random.choice(window['bots']) if decision.respond else None
            addressed = False
        else:  # whisper
            decision = chatter_social.decide_whisper(probe['text'])
            speaker = window['bots'][0] if decision.respond else None
            addressed = True
        outcome['decision'] = {'respond': decision.respond, 'reason': decision.reason, 'speaker': speaker}
        if not decision.respond:
            outcome['suppressed'].append({'stage': 'decision', 'reason': decision.reason})
            return
        if not self.live:
            outcome['content_skipped'] = True
            return
        speaker_row = self.bot(speaker)
        live = None
        if window.get('live'):
            from chatter_live import parse_live
            rows = []
            for name, state in window['live'].items():
                b = self.bot(name)
                rows.append({'g': b['guid'], 'pt': 0, 'pp': state.get('pp', 100), 'a': 1, 'c': 0, 'hp': 100,
                             'role': b['role']})
            live = parse_live({'live': {'t': int(time.time() * 1000), 'bots': rows}})
        expiry = {'party': PARTY_EXPIRY, 'whisper': WHISPER_EXPIRY, 'general': GENERAL_EXPIRY}[surface]
        pickup = PICKUP[surface]
        notes = {'party': f'Only your party can read this: {asker}' + (f', {", ".join(humans)}' if humans else '') + '.',
                 'whisper': f'Private whisper between you and {asker}.',
                 'general': 'Zone-wide General channel; strangers read it.'}
        labels = {'party': 'group_player_msg', 'whisper': 'bot_player_whisper', 'general': 'general_player_msg'}
        from chatter_reply import generate_reactive_reply
        started = time.monotonic()
        result = generate_reactive_reply(
            client=self.client, config=self.config,
            speaker={k: speaker_row[k] for k in ('guid', 'name', 'class', 'race', 'level', 'gender')},
            channel=surface, asker=asker, message=probe['text'], transcript=hist, audience_note=notes[surface],
            live=live, intents=[], deadline=started + expiry - pickup, label=labels[surface],
            allow_fallback=addressed or '?' in probe['text'])
        model_s = time.monotonic() - started
        if not result.message:
            outcome['suppressed'].append({'stage': 'generation', 'reason': result.stats.get('rejected') or 'empty'})
            return
        left = expiry - pickup - model_s
        delay = self.reply_delay(result.message, len(probe['text']), left, surface)
        send = pickup + model_s + delay
        self.deliver(window, outcome, speaker, result.message, send, expiry, surface)

    def _delivery_drop(self, window, superseding):
        """The revision's own delivery rule for a Party/General reply after newer human lines.

        Revisions with the resolver (PartyReplyDropReason / ReactiveReplyDropReason
        in src, line_resolves in tools) drop a reply to a question only when a
        newer line resolves it; earlier revisions were content-blind.
        """
        try:
            from chatter_social import line_resolves, shape_line
        except ImportError:
            return 'superseded_by_human'
        if 'PartyReplyDropReason' not in self.src_text:
            return 'superseded_by_human'
        probe = window['probe']
        pending = shape_line(probe['text'])
        if not pending.question:
            return 'superseded_by_human'
        asker = 1
        for line in superseding:
            who = 1 if line['who'] == probe['who'] else 2
            if line_resolves(pending, asker, shape_line(line['text']), who):
                return 'answered_by_human'
        return ''

    def deliver(self, window, outcome, speaker, text, send, expiry, surface):
        later = [l for l in window.get('later', []) if not self.is_bot(l['who'])]
        if send > expiry:
            outcome['suppressed'].append({'stage': 'delivery', 'reason': 'expired', 'speaker': speaker,
                                          'text': text, 't': round(send, 2)})
            return
        superseding = [l for l in later if l['t'] < send]
        asker = window['probe']['who']
        if surface in ('party', 'general') and self.cpp_party_supersede and superseding:
            reason = self._delivery_drop(window, superseding)
            if reason:
                outcome['suppressed'].append({'stage': 'delivery', 'reason': reason, 'speaker': speaker,
                                              'text': text, 't': round(send, 2)})
                return
        if surface == 'guild':
            same = [l for l in superseding if l['who'] == asker]
            other = [l for l in superseding if l['who'] != asker]
            if same or (other and self.cpp_guild_supersede):
                outcome['suppressed'].append({'stage': 'delivery', 'reason': 'guild_superseded', 'speaker': speaker,
                                              'text': text, 't': round(send, 2)})
                return
        outcome['lines'].append({'t': round(send, 2), 'bot': speaker, 'text': text,
                                 'after_human_answer': bool(superseding)})

    def guild(self, window, outcome):
        import chatter_guild_player as gp
        from chatter_shared import find_addressed_bot, should_reply_to_optional_casual
        probe = window['probe']
        asker = probe['who']
        bots = [self.bot(n) for n in window['bots']]
        hist = self.rows(window)
        candidates = [{'guid': b['guid'], 'name': b['name'], 'zone_id': 1519, 'map_id': 0,
                       'speaker': {'class': b['class'], 'race': b['race'], 'level': b['level'], 'gender': b['gender'],
                                   'traits': self.traits(b['name']), 'tone': '', 'backstory': ''}} for b in bots]
        recent = [{'speaker_name': r['speaker_name'], 'is_bot': r['is_bot'], 'message': r['message'],
                   'source_kind': 'bot' if r['is_bot'] else 'player'} for r in hist]
        mode = gp.get_chatter_mode(self.config)
        context = gp._format_session_context('', recent, mode)
        names = [c['name'] for c in candidates]
        gate = getattr(gp, 'guild_turn_gate', None)
        if gate is not None:
            reason = gate(probe['text'], asker, recent, names, [h for h in window.get('humans', []) if h != asker])
            if reason:
                outcome['decision'] = {'respond': False, 'reason': reason}
                outcome['suppressed'].append({'stage': 'decision', 'reason': reason})
                return
        if not self.live:
            outcome['content_skipped'] = True
            outcome['decision'] = {'respond': None, 'reason': 'needs_model_addressee_analysis'}
            return
        addressed = find_addressed_bot(probe['text'], names, client=self.client, config=self.config,
                                       chat_history=context)
        if not addressed.get('bot') and not addressed.get('multi_addressed'):
            target = gp._immediately_prior_bot(recent, candidates, asker, probe['text'])
            if target:
                addressed = dict(addressed, bot=target)
        if not should_reply_to_optional_casual(self.config, addressed):
            outcome['decision'] = {'respond': False, 'reason': 'optional_casual_rng', 'analysis': addressed}
            outcome['suppressed'].append({'stage': 'decision', 'reason': 'optional_casual_rng'})
            return
        if addressed.get('reply_optional') or (addressed.get('brief_casual') and not addressed.get('multi_addressed')):
            topology, count = 'single', 1
        else:
            topology, count = gp._choose_topology(self.config, len(candidates), bool(addressed.get('multi_addressed')))
            if hasattr(gp, '_question_topology'):
                topology, count = gp._question_topology(probe['text'], topology, count)
        responders = gp._select_responders(candidates, str(addressed.get('bot') or ''), count,
                                           gp._recent_bot_names(recent), 60)
        responders = [r for r in responders if gp.willing_to_speak(
            r['name'], r['guid'], mode,
            directly_addressed=bool(addressed.get('bot') == r['name'] or addressed.get('multi_addressed')))]
        outcome['decision'] = {'respond': bool(responders), 'reason': topology, 'analysis': addressed,
                               'responders': [r['name'] for r in responders]}
        if not responders:
            outcome['suppressed'].append({'stage': 'decision', 'reason': 'unwilling'})
            return
        metadata = {'guild_brief_casual': bool(addressed.get('brief_casual'))}
        started = time.monotonic()
        if topology == 'single':
            messages = gp._generate_single_reply(None, self.client, self.config, 0, responders[0], 'Lanterns',
                                                 'Alliance', asker, probe['text'], context, False, False, False,
                                                 metadata)
        else:
            messages = gp._generate_multi_reply(None, self.client, self.config, 0, responders, topology, 'Lanterns',
                                                'Alliance', asker, probe['text'], context, False, False, False,
                                                metadata)
        model_s = time.monotonic() - started
        messages = [m for m in (messages or []) if m.get('message')]
        delays = gp._reply_delays(messages, probe['text'], self.config) if messages else []
        debounce = float(self.config.get('LLMChatter.GuildChatter.PlayerReplies.DebounceSeconds', 0) or 0)
        for message, delay in zip(messages, delays):
            send = debounce + PICKUP['guild'] + model_s + delay
            name = message.get('name') or message.get('speaker') or responders[0]['name']
            self.deliver(window, outcome, name, message['message'], send, 120.0, 'guild')

    def join_burst(self, window, outcome):
        from chatter_llm import call_llm
        from chatter_shared import calculate_dynamic_delay
        import chatter_group_prompts as g
        try:
            import chatter_variety
        except ImportError:
            chatter_variety = None
        human = window['humans'][0]
        members = [human]
        said = []
        for join in window['joins']:
            name = join['bot']
            members.append(name)
            if chatter_variety is not None and hasattr(chatter_variety, 'greeting_slot'):
                if not chatter_variety.greeting_slot(1, self.config, now=1000.0 + join['t']):
                    outcome['suppressed'].append({'stage': 'decision', 'reason': 'greeting_crowd_limit',
                                                  'speaker': name, 't': join['t']})
                    continue
            else:
                outcome['farewell_generations'] = outcome.get('farewell_generations', 0) + 1
            if not self.live:
                outcome['content_skipped'] = True
                outcome['lines'].append({'t': join['t'], 'bot': name, 'text': None})
                continue
            bot = self.bot(name)
            history = '\n'.join(f'{s}: {t}' for s, t in said[-6:])
            prompt = g.build_bot_greeting_prompt(bot, self.traits(name), 'normal', chat_history=history,
                                                 members=list(members), player_name=human,
                                                 group_size=len(members))
            started = time.monotonic()
            response = call_llm(self.client, prompt, self.config, max_tokens_override=60,
                                context=f'greeting:{name}', label='group_greeting')
            text = self.line_from_response(response, name)
            if text:
                try:
                    from chatter_group import _varied_line
                    text = _varied_line('greeting', text, self.client, prompt, self.config, 60, f'greeting:{name}',
                                        'group_greeting', name)
                except ImportError:
                    pass
            model_s = time.monotonic() - started
            if not text:
                outcome['suppressed'].append({'stage': 'generation', 'reason': 'empty_or_stale', 'speaker': name})
                continue
            send = join['t'] + 1.0 + model_s + calculate_dynamic_delay(len(text), self.config)
            said.append((name, text))
            outcome['lines'].append({'t': round(send, 2), 'bot': name, 'text': text})

    def callout_burst(self, window, outcome):
        from chatter_llm import call_llm
        import chatter_group_prompts as g
        try:
            import chatter_variety
        except ImportError:
            chatter_variety = None
        deadline = window['expect'].get('deadline_s', 5)
        for call in window['callouts']:
            name = call['bot']
            if chatter_variety is not None and hasattr(chatter_variety, 'callout_slot'):
                if not chatter_variety.callout_slot(1, self.config, now=2000.0 + call['t']):
                    outcome['suppressed'].append({'stage': 'decision', 'reason': 'callout_burst_limit',
                                                  'speaker': name, 't': call['t']})
                    continue
            if not self.live:
                outcome['content_skipped'] = True
                outcome['lines'].append({'t': call['t'], 'bot': name, 'text': None})
                continue
            prompt = g.build_low_health_callout_prompt(self.bot(name), self.traits(name), window['enemy'], 'normal')
            started = time.monotonic()
            response = call_llm(self.client, prompt, self.config, max_tokens_override=60,
                                context=f'lowhp:{name}', label='reaction_low_health')
            text = self.line_from_response(response, name)
            model_s = time.monotonic() - started
            if not text:
                outcome['suppressed'].append({'stage': 'generation', 'reason': 'empty', 'speaker': name})
                continue
            send = call['t'] + 1.0 + model_s
            outcome['lines'].append({'t': round(send, 2), 'bot': name, 'text': text,
                                     'late': send - call['t'] > deadline})

    def single_event(self, window, outcome):
        from chatter_llm import call_llm
        import chatter_group_prompts as g
        name = window['bot']
        bot, traits = self.bot(name), self.traits(name)
        kind = window['kind']
        if kind == 'death':
            prompt = g.build_death_reaction_prompt(bot, traits, window['dead'], window['killer'], 'normal',
                                                   is_player_death=window['dead'] in self.roster['humans'])
            label = 'reaction_death'
        elif kind == 'loot':
            prompt = g.build_loot_reaction_prompt(bot, traits, window['item'], window['quality'], 'normal',
                                                  looter_name=window['looter'])
            label = 'reaction_loot'
        else:  # combat_start
            prompt = g.build_combat_reaction_prompt(bot, traits, window['enemy'], False, 'normal',
                                                    is_elite=bool(window.get('elite')))
            label = 'reaction_combat'
        outcome['decision'] = {'respond': True, 'reason': 'event', 'speaker': name}
        if not self.live:
            outcome['content_skipped'] = True
            return
        started = time.monotonic()
        response = call_llm(self.client, prompt, self.config, max_tokens_override=60, context=f'{label}:{name}',
                            label=label)
        text = self.line_from_response(response, name)
        model_s = time.monotonic() - started
        if not text:
            outcome['suppressed'].append({'stage': 'generation', 'reason': 'empty', 'speaker': name})
            return
        outcome['lines'].append({'t': round(1.0 + model_s, 2), 'bot': name, 'text': text})

    def idle(self, window, outcome):
        import chatter_lifecycle
        from chatter_shared import calculate_dynamic_delay
        clock = [0.0]
        base = chatter_lifecycle.Lifecycle(clock=lambda: clock[0])
        scope = 'party:1'
        humans = [r for r in self.rows(window, include_probe=False) if not r['is_bot']]
        for row in humans:
            clock[0] = 1000.0 + row['t']
            base.note_player(scope)
        clock[0] = 1000.0
        ok, reason = base.admit_initiation(scope, conversation=True, talkativeness=50)
        outcome['decision'] = {'respond': ok, 'reason': reason}
        if not ok:
            outcome['suppressed'].append({'stage': 'decision', 'reason': reason})
            return
        send = 1.0 + 1.0 + calculate_dynamic_delay(40, self.config)
        last_human = max((r['t'] for r in humans), default=-999)
        if send - last_human < PARTY_EXPIRY:  # C++ party_idle_audience_busy
            outcome['suppressed'].append({'stage': 'delivery', 'reason': 'party_idle_audience_busy'})
            return
        outcome['lines'].append({'t': round(send, 2), 'bot': window['bots'][0], 'text': None,
                                 'idle_conversation': True})

    def run(self, window, sample):
        random.seed(seed_for(window['id'], sample))
        self.reset_state()
        if self.meter:
            self.meter.window_calls = []
        outcome = {'window': window['id'], 'split': window['split'], 'surface': window['surface'],
                   'case': window['case'], 'sample': sample, 'rev': self.args.rev, 'model': self.args.model,
                   'lines': [], 'suppressed': []}
        handler = {'reply': self.reply_dispatch, 'join_burst': self.join_burst, 'callout_burst': self.callout_burst,
                   'death': self.single_event, 'loot': self.single_event, 'combat_start': self.single_event,
                   'idle': self.idle}[window['kind']]
        try:
            handler(window, outcome)
        except Cap:
            outcome['error'] = 'request_cap'
        except Exception as error:
            outcome['error'] = f'{type(error).__name__}: {error}'[:300]
        if self.meter:
            outcome['calls'] = list(self.meter.window_calls)
        return outcome

    def reply_dispatch(self, window, outcome):
        if window['surface'] == 'guild':
            return self.guild(window, outcome)
        if window['surface'] == 'general':
            return self.general(window, outcome)
        return self.reactive(window, outcome)

    def general(self, window, outcome):
        """process_player_general_msg_event: social gate, addressee analysis, optional-casual RNG,
        legacy General prompt, then the 30% conversation chance (a second bot line)."""
        import chatter_general as gen
        import chatter_social
        from chatter_shared import find_addressed_bot, should_reply_to_optional_casual
        probe = window['probe']
        asker = probe['who']
        hist = self.rows(window)
        social = chatter_social.decide_general(probe['text'], hist, self.guid(asker))
        if not social.respond:
            outcome['decision'] = {'respond': False, 'reason': social.reason}
            outcome['suppressed'].append({'stage': 'decision', 'reason': social.reason})
            return
        mode = gen.get_chatter_mode(self.config)
        chat_hist = gen._format_general_history(hist)
        names = list(window['bots'])
        conversation = len(names) >= 2 and random.randint(1, 100) <= int(
            self.config.get('LLMChatter.GeneralChat.ConversationChance', 30))
        if not self.live:
            outcome['content_skipped'] = True
            outcome['decision'] = {'respond': None, 'reason': 'needs_model_addressee_analysis'}
            return
        analysis = find_addressed_bot(probe['text'], names, client=self.client, config=self.config,
                                      chat_history=chat_hist)
        if analysis.get('reply_optional') or (analysis.get('brief_casual') and not analysis.get('multi_addressed')):
            conversation = False
        speaker = analysis.get('bot') if analysis.get('bot') in names else random.choice(names)
        bot = self.bot(speaker)
        if not gen.willing_to_speak(speaker, bot['guid'], mode,
                                    directly_addressed=speaker.casefold() in probe['text'].casefold()):
            outcome['decision'] = {'respond': False, 'reason': 'unwilling', 'analysis': analysis}
            outcome['suppressed'].append({'stage': 'decision', 'reason': 'unwilling'})
            return
        if not should_reply_to_optional_casual(self.config, analysis):
            outcome['decision'] = {'respond': False, 'reason': 'optional_casual_rng', 'analysis': analysis}
            outcome['suppressed'].append({'stage': 'decision', 'reason': 'optional_casual_rng'})
            return
        outcome['decision'] = {'respond': True, 'reason': 'conversation' if conversation else 'statement',
                               'speaker': speaker, 'analysis': analysis}
        traits = gen.resolve_player_personality(speaker, mode=mode, guid=bot['guid'])[0]
        prompt = gen._build_general_response_prompt(
            speaker, bot['race'], bot['class'], bot['level'], bot['gender'], traits, asker, probe['text'],
            window.get('zone', 'Westfall'), chat_hist, mode,
            recent_messages=[r['message'] for r in hist if r['is_bot']], allow_action=False,
            brief_casual=bool(analysis.get('brief_casual')))
        from chatter_llm import call_llm
        started = time.monotonic()
        response = call_llm(self.client, prompt, self.config, max_tokens_override=200,
                            context=f'gen-msg:{speaker}', label='general_player_msg')
        text = self.line_from_response(response, speaker)
        model_s = time.monotonic() - started
        if not text:
            outcome['suppressed'].append({'stage': 'generation', 'reason': 'empty'})
            return
        delay = self.reply_delay(text, len(probe['text']), GENERAL_EXPIRY - PICKUP['general'] - model_s, 'general')
        send = PICKUP['general'] + model_s + delay
        self.deliver(window, outcome, speaker, text, send, GENERAL_EXPIRY, 'general')
        if conversation and outcome['lines']:
            other = [n for n in names if n != speaker][0]
            outcome['lines'].append({'t': round(send + 6.0, 2), 'bot': other, 'text': None,
                                     'conversation_followup': True})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--tools', required=True)
    parser.add_argument('--src', required=True)
    parser.add_argument('--rev', required=True)
    parser.add_argument('--model', default='gpt-6-luna')
    parser.add_argument('--reasoning-effort', default='')
    parser.add_argument('--split', default='dev', choices=('dev', 'holdout', 'all'))
    parser.add_argument('--only', default='')
    parser.add_argument('--samples', type=int, default=3)
    parser.add_argument('--out', required=True)
    parser.add_argument('--authorize-paid-requests', action='store_true')
    parser.add_argument('--max-requests', type=int, default=0)
    parser.add_argument('--batch', default='')
    args = parser.parse_args()
    sys.path.insert(0, str(Path(args.tools).resolve()))
    sys.path.append(str(HERE))
    import logging
    logging.basicConfig(level=getattr(logging, os.environ.get("REPLAY_LOG", "WARNING")))
    roster, windows = load()
    windows = [w for w in windows if args.split == 'all' or w['split'] == args.split]
    if args.only:
        wanted = set(args.only.split(','))
        windows = [w for w in windows if w['id'] in wanted]
    if args.authorize_paid_requests:
        import paid_budget
        args.batch = args.batch or f'replay-{args.rev}-{args.model}-{args.split}-{int(time.time())}'
        worst = paid_budget.Ledger().reserve(args.batch, args.model, args.max_requests, 4500, 400)
        print(f'reserved ${worst:.4f} for {args.max_requests} requests ({args.batch})', flush=True)
    replay = Replay(args, roster)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f'{args.rev}-{args.model}-{args.split}.jsonl'
    with open(path, 'w', encoding='utf-8') as handle:
        for window in windows:
            for sample in range(args.samples):
                outcome = replay.run(window, sample)
                handle.write(json.dumps(outcome, ensure_ascii=False) + '\n')
                handle.flush()
                print(f"{window['id']:32} s{sample} lines={len(outcome['lines'])} "
                      f"supp={[s['reason'] for s in outcome['suppressed']]} {outcome.get('error', '')}", flush=True)
    if args.authorize_paid_requests:
        import paid_budget
        state = paid_budget.Ledger().settle(args.batch)
        calls = replay.meter.calls if replay.meter else []
        print(json.dumps({'requests': len(calls), 'tokens_in': sum(c.get('prompt_tokens', 0) for c in calls),
                          'tokens_out': sum(c.get('completion_tokens', 0) for c in calls),
                          'retries_or_errors': sum(1 for c in calls if c.get('error')), 'budget': state}))
    print('wrote', path)


if __name__ == '__main__':
    main()
