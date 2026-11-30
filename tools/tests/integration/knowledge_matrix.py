#!/usr/bin/env python3
"""Question-to-evidence matrix for the knowledge audit (no model calls).

Each case in ``tests/fixtures/knowledge_matrix_v1.json`` is run through the
real handlers with the real knowledge engine:

- party:   ``detect_intents`` on the raw line, then ``generate_reactive_reply``
           (Party channel, live state built from the case's world, a stub
           client returning each candidate reply). Covers lookup, filtering,
           evidence rendering, prompt assembly, the reply guards and fallback.
- whisper: the same handler on the whisper channel.
- general: ``chatter_reply.with_public_knowledge`` (the General handler's
           knowledge step, with the asker's zone) and ``chatter_factual.check``
           on each candidate against that DATA.
- guild:   ``chatter_surfaces._knowledge`` with the guild_player policy.

The world database is either the live realm, read read-only and recorded
(``--record``), or the frozen recording ``knowledge_realm_v1.json`` (default).
A replayed run that needs a query the recording lacks fails loudly, so the
fixture and the engine cannot drift silently.

    python knowledge_matrix.py                      # replay, print the matrix and scores
    python knowledge_matrix.py --record --conf C:/Azerothcore-Install/configs/worldserver.conf
    python knowledge_matrix.py --json out.json
"""

import argparse
import datetime
import decimal
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

HERE = Path(__file__).resolve().parent
TOOLS = HERE.parents[1]
FIXTURES = TOOLS / 'tests' / 'fixtures'
MATRIX = FIXTURES / 'knowledge_matrix_v1.json'
REALM = FIXTURES / 'knowledge_realm_v1.json'
SURFACES = ('party', 'whisper', 'general', 'guild')
SPEAKER = {'guid': 910006, 'name': 'Vessa', 'class': 'Mage', 'race': 'Gnome', 'level': 30, 'gender': 'female'}


def _plain(value):
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat(sep=' ')
    if isinstance(value, (bytes, bytearray)):
        return value.decode('utf-8', 'replace')
    return value


def _key(sql, params):
    return sql + ' | ' + json.dumps([_plain(p) for p in params])


class Recorder:
    """Live read-only reader that keeps every result for the frozen fixture."""

    def __init__(self, reader):
        self.reader = reader
        self.rows = {}
        self.ms = {}
        self._revision = reader.revision()

    def query(self, sql, params=(), deadline=None):
        started = time.perf_counter()
        rows = self.reader.query(sql, params, deadline)
        self.ms.setdefault(_key(sql, params), round((time.perf_counter() - started) * 1000, 1))
        rows = [{k: _plain(v) for k, v in r.items()} for r in rows]
        self.rows[_key(sql, params)] = rows
        return [dict(r) for r in rows]

    def revision(self):
        return self._revision

    def close(self):
        pass


class Replay:
    def __init__(self, data):
        self.rows = data['rows']
        self._revision = data['revision']
        self.missing = []

    def query(self, sql, params=(), deadline=None):
        key = _key(sql, params)
        if key not in self.rows:
            self.missing.append(key)
            raise KeyError(f'query not in recording: {key[:160]}')
        return [dict(r) for r in self.rows[key]]

    def revision(self):
        return self._revision

    def close(self):
        pass


def _live(world):
    if world.get('x') is None:
        return None
    bot = {'g': SPEAKER['guid'], 'm': world['map_id'], 'x': world['x'], 'y': world['y'], 'a': 1, 'c': 0, 'hp': 100,
           'pt': 0, 'pp': 80, 'd': world.get('difficulty', 0), 'role': 'dps'}
    return {'t': int(time.time() * 1000), 'anchor': {'m': world['map_id'], 'd': world.get('difficulty', 0)},
            'bots': [bot], '_captured': time.time()}


def _client(text):
    client = MagicMock()
    reply = SimpleNamespace(content=json.dumps({'message': text}), tool_calls=None, refusal=None)
    client.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=reply, finish_reason='stop')], usage=None)
    return client


def run(record_conf=None, tools=None, matrix=None, include_untouched=True):
    sys.path.insert(0, str(Path(tools).resolve()) if tools else str(TOOLS))
    sys.path.insert(0, str(HERE))
    import chatter_knowledge
    import chatter_lifecycle
    import chatter_surfaces
    import chatter_unslop
    from chatter_knowledge import detect_intents
    from chatter_reply import generate_reactive_reply, with_public_knowledge
    from chatter_shared import PromptParts
    from chatter_factual import check as factual_check

    data = json.loads(Path(matrix or MATRIX).read_text(encoding='utf-8'))
    if record_conf:
        from realm_ro import Reader, connect
        reader = Recorder(Reader(connect(record_conf, 'world')))
    else:
        reader = Replay(json.loads(REALM.read_text(encoding='utf-8')))
    config = {'LLMChatter.Provider': 'openai', 'LLMChatter.Model': 'gpt-6-luna', 'LLMChatter.OpenAI.ApiKey': 'x',
              'LLMChatter.Knowledge.Enable': '1', 'LLMChatter.LLM.MaxRetries': '0',
              'LLMChatter.Knowledge.MaxLookupsPerTurn': '2'}
    saved = (chatter_surfaces._enabled, dict(chatter_surfaces._stats), chatter_lifecycle._registry,
             chatter_unslop._enabled, chatter_unslop._reject_soft, chatter_knowledge._engine)
    chatter_surfaces.configure(config)
    chatter_knowledge.configure(config, reader)
    links = data['links']
    cases = list(data['cases']) + ([dict(c, kind='untouched', category='untouched') for c in data['untouched_paraphrases']]
                                   if include_untouched else [])
    rows = []
    try:
        for case in cases:
            raw = case['question'].format(**links)
            world = dict(data['worlds'][case['world']])
            row = {'id': case['id'], 'category': case['category'], 'kind': case['kind'], 'question': raw,
                   'expect': case['expect'], 'surfaces': {}}
            intents = detect_intents(raw)
            row['intents'] = [i.kind for i in intents]
            for surface in SURFACES:
                row['surfaces'][surface] = _surface(surface, raw, world, intents, case, config,
                                                    generate_reactive_reply, with_public_knowledge, PromptParts,
                                                    factual_check, chatter_surfaces, chatter_knowledge)
            rows.append(row)
    finally:
        (chatter_surfaces._enabled, stats, chatter_lifecycle._registry,
         chatter_unslop._enabled, chatter_unslop._reject_soft, chatter_knowledge._engine) = saved
        chatter_surfaces._stats.clear()
        chatter_surfaces._stats.update(stats)
    if record_conf:
        REALM.write_text(json.dumps({
            'note': 'Read-only results of the knowledge engine\'s own SQL on the live realm world DB, for '
                    'knowledge_matrix.py replay. World data only: no characters, accounts or chat.',
            'captured': datetime.datetime.now().isoformat(timespec='seconds'),
            'revision': reader.revision(), 'query_ms': reader.ms, 'rows': reader.rows}, indent=0, sort_keys=True),
            encoding='utf-8')
    return rows, score(rows), (reader.missing if isinstance(reader, Replay) else [])


def _sent_evidence(client):
    calls = client.chat.completions.create.call_args_list
    if not calls:
        return []
    messages = calls[0].kwargs.get('messages') or []
    text = '\n'.join(str(m.get('content', '')) for m in messages if isinstance(m, dict))
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith('{"kind"'):
            try:
                record = json.loads(line)
            except ValueError:
                continue
            out.append({'kind': record.get('kind'), 'status': record.get('status'), 'line': line})
    return out


def _evidence_summary(used):
    return [{'kind': e.kind, 'status': e.status, 'line': e.render()} for e in used]


def _surface(surface, raw, world, intents, case, config, generate, with_public, PromptParts, factual_check,
             chatter_surfaces, chatter_knowledge):
    replies = case.get('replies') or [{'text': 'ok', 'expect': 'any'}]
    if surface in ('party', 'whisper'):
        out = {'replies': []}
        for reply in replies:
            event = {'event_type': 'bot_group_player_msg' if surface == 'party' else 'bot_player_whisper',
                     'extra_data': {'player_message': raw, 'group_id': 1}}
            metadata = {}
            with chatter_surfaces.dispatch_context(None, event):
                client = _client(reply['text'])
                result = generate(
                    client=client, config=config, speaker=SPEAKER, channel=surface, asker='Tamsin',
                    message=raw, transcript=(), audience_note='synthetic', live=_live(world), intents=list(intents),
                    deadline=None, label='group_player_msg' if surface == 'party' else 'bot_player_whisper',
                    allow_fallback=True, metadata=metadata,
                    world_hint={k: world.get(k) for k in ('map_id', 'zone_id') if world.get(k) is not None})
            if 'evidence' not in out:
                # The DATA lines exactly as the model received them (after budget trimming).
                out['evidence'] = _sent_evidence(client)
            outcome = ('silence' if not result.message else 'fallback' if result.fallback else
                       'answer' if result.message.strip().casefold() == reply['text'].strip().casefold() else 'changed')
            out['replies'].append({'text': reply['text'], 'expect': reply['expect'], 'outcome': outcome,
                                   'delivered': result.message or '', 'rejected': metadata.get('rejected', '')})
        return out
    if surface == 'general':
        prompt, kinds = with_public(config, PromptParts('Q', 'S'), raw, None, zone_id=world.get('zone_id'))
        text = prompt.user_prompt
        lines = [l for l in text.splitlines() if l.startswith('{"kind"')]
        out = {'evidence': [{'kind': json.loads(l)['kind'], 'status': json.loads(l)['status'], 'line': l}
                            for l in lines], 'replies': []}
        for reply in replies:
            reason = factual_check(reply['text'], text, raw)
            out['replies'].append({'text': reply['text'], 'expect': reply['expect'],
                                   'outcome': 'silence' if reason else 'answer', 'rejected': reason})
        return out
    policy = chatter_surfaces.SURFACES['guild_player']
    current = SimpleNamespace(extra={'player_message': raw})
    found = chatter_surfaces._knowledge(policy, current, config)
    return {'evidence': [{'kind': e.kind, 'status': e.status, 'line': e.render()} for e in found], 'replies': []}


_STATUS_WORD = {'found': 'verified', 'partial': 'incomplete search', 'ambiguous': 'several matches',
                'not_found': 'no matching record', 'unsupported': 'cannot be answered', 'unavailable': 'lookup failed'}


def judge(surface_out, expect):
    """(retrieved, entity_ok) for one surface against the case expectation."""
    want = expect.get('retrieve')
    knowledge = [e for e in surface_out.get('evidence', []) if e['kind'] not in ('live_self', 'rare_seen')]
    if want is None:
        return (not knowledge), True
    hits = [e for e in surface_out.get('evidence', []) if e['kind'] == want]
    if expect.get('status'):
        hits = [e for e in hits if any(e['status'] == s or e['status'].startswith(_STATUS_WORD.get(s, s))
                                       for s in expect['status'])]
    if not hits:
        return False, False
    text = ' '.join(e['line'] for e in hits)
    ok = all(t in text for t in (expect.get('entity'), expect.get('also')) if t)
    if expect.get('not_entity') and expect['not_entity'] in text:
        ok = False
    return True, ok


def score(rows):
    out = {}
    for surface in SURFACES:
        per = {}
        for r in rows:
            if r['kind'] == 'untouched':
                continue
            s = r['surfaces'][surface]
            got, ent = judge(s, r['expect'])
            cat = per.setdefault(r['category'], {'cases': 0, 'retrieved': 0, 'entity_ok': 0, 'bad_delivered': 0,
                                                 'bad_total': 0, 'good_delivered': 0, 'good_total': 0})
            cat['cases'] += 1
            cat['retrieved'] += got
            cat['entity_ok'] += ent
            for rep in s.get('replies', []):
                if rep['expect'] == 'silence_or_fallback':
                    cat['bad_total'] += 1
                    cat['bad_delivered'] += rep['outcome'] == 'answer'
                elif rep['expect'] == 'answer':
                    cat['good_total'] += 1
                    cat['good_delivered'] += rep['outcome'] == 'answer'
        out[surface] = per
    untouched = [r for r in rows if r['kind'] == 'untouched']
    out['untouched_party'] = {'cases': len(untouched),
                              'retrieved_and_entity_ok': sum(all(judge(r['surfaces']['party'], r['expect']))
                                                             for r in untouched)}
    return out


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--record', action='store_true', help='read the live realm (read-only) and refreeze')
    parser.add_argument('--conf', default=r'C:/Azerothcore-Install/configs/worldserver.conf')
    parser.add_argument('--tools', default='')
    parser.add_argument('--json', default='')
    args = parser.parse_args()
    rows, summary, missing = run(args.conf if args.record else None, args.tools or None)
    for r in rows:
        party = r['surfaces']['party']
        got, ent = judge(party, r['expect'])
        kinds = ','.join(f"{e['kind']}:{e['status'][:10]}" for e in party.get('evidence', [])) or '-'
        outs = ' '.join(f"[{x['expect'][:6]}->{x['outcome']}]" for x in party.get('replies', []) if x['expect'] != 'any')
        flags = ''.join(f" {s[0].upper()}{'+' if all(judge(r['surfaces'][s], r['expect'])) else '-'}"
                        for s in ('general', 'guild', 'whisper'))
        print(f"{r['id'][:28]:28} {r['kind'][:12]:12} intents={','.join(r['intents']) or '-':22} "
              f"party: {'R' if got else '.'}{'E' if ent else '.'} {kinds[:46]:46} {outs}{flags}")
    print(json.dumps(summary, indent=1))
    if missing:
        print('MISSING FROM RECORDING:', len(missing))
    if args.json:
        Path(args.json).write_text(json.dumps({'rows': rows, 'summary': summary}, indent=1, default=str),
                                   encoding='utf-8')


if __name__ == '__main__':
    main()
