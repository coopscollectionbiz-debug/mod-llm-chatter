#!/usr/bin/env python3
"""Trace player-question fixtures through the real handlers (no model calls).

For every question:

- party command filter: ``chatter_group._is_playerbot_command`` (True means
  Chatter stays silent and only Playerbots may act);
- intents: ``chatter_knowledge.detect_intents``;
- Party and whisper: ``generate_reactive_reply`` once with the confident claim
  and once with the hedge (stub client), evidence read from what the model got.
  A case's ``prior`` line is sent first by the same asker (or ``prior_asker``)
  in the same window, so a follow-up sees whatever the handler kept;
- General: ``with_public_knowledge`` and ``chatter_factual.check`` on both;
- Guild: ``chatter_surfaces._knowledge`` evidence and the same check.

Outcomes stop at validation: 'sent' means the handler returned the line for
queueing. Nothing here observes delivery or a game client.

World data comes from the live realm read read-only (``--record``, merged into
the recording so several candidates can replay) or from the frozen recording.

    python question_inventory.py [--questions player_questions_heldout_v1.json] [--record] [--json out.json]
"""

import argparse
import datetime
import json
from pathlib import Path
import sys
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
TOOLS = HERE.parents[1]
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(HERE))

import knowledge_matrix as km  # noqa: E402

FIXTURES = TOOLS / 'tests' / 'fixtures'
QUESTIONS = FIXTURES / 'player_questions_v1.json'
WORLDS = json.loads(km.MATRIX.read_text(encoding='utf-8'))['worlds']
ASKERS = {'Tamsin': 5001, 'Brannoc': 5002}


def realm_file(questions):
    stem = Path(questions).stem.replace('player_questions', 'player_questions_realm')
    return FIXTURES / (stem + '.json' if stem != Path(questions).stem else 'player_questions_realm_v1.json')


def _outcome(result, text):
    if not result.message:
        return 'silence'
    if result.fallback:
        return 'fallback'
    return 'answer' if result.message.strip().casefold() == text.strip().casefold() else 'changed'


def _reset_followups():
    try:
        import chatter_followup
        chatter_followup.reset()
    except ImportError:
        pass


def run(record_conf=None, questions=QUESTIONS):
    import chatter_knowledge
    import chatter_lifecycle
    import chatter_surfaces
    import chatter_unslop
    from chatter_factual import check as factual_check
    from chatter_group import _is_playerbot_command
    from chatter_knowledge import detect_intents
    from chatter_reply import generate_reactive_reply, with_public_knowledge
    from chatter_shared import PromptParts

    data = json.loads(Path(questions).read_text(encoding='utf-8'))
    realm = realm_file(questions)
    previous = json.loads(realm.read_text(encoding='utf-8')) if realm.exists() else None
    if record_conf:
        from realm_ro import Reader, connect
        reader = km.Recorder(Reader(connect(record_conf, 'world')))
    else:
        reader = km.Replay(previous)
    config = {'LLMChatter.Provider': 'openai', 'LLMChatter.Model': 'gpt-6-luna', 'LLMChatter.OpenAI.ApiKey': 'x',
              'LLMChatter.Knowledge.Enable': '1', 'LLMChatter.LLM.MaxRetries': '0'}
    saved = (chatter_surfaces._enabled, dict(chatter_surfaces._stats), chatter_lifecycle._registry,
             chatter_unslop._enabled, chatter_unslop._reject_soft, chatter_knowledge._engine)
    chatter_surfaces.configure(config)
    chatter_knowledge.configure(config, reader)

    def party_turn(surface, raw, world, asker, text):
        intents = detect_intents(raw)
        event = {'event_type': 'bot_group_player_msg' if surface == 'party' else 'bot_player_whisper',
                 'subject_guid': ASKERS[asker],
                 'extra_data': {'player_message': raw, 'group_id': 1, 'player_name': asker,
                                'zone_id': world.get('zone_id') or 0}}
        metadata = {}
        client = km._client(text)
        with chatter_surfaces.dispatch_context(None, event):
            result = generate_reactive_reply(
                client=client, config=config, speaker=km.SPEAKER, channel=surface, asker=asker,
                message=raw, transcript=(), audience_note='synthetic', live=km._live(world),
                intents=list(intents), deadline=None, label='group_player_msg', allow_fallback=True,
                metadata=metadata,
                world_hint={k: world.get(k) for k in ('map_id', 'zone_id') if world.get(k) is not None})
        return result, metadata, client

    rows = []
    try:
        for q in data['questions']:
            raw = q['q'].format(**data['links'])
            world = dict(WORLDS[q['world']])
            intents = detect_intents(raw)
            row = {'id': q['id'], 'area': q['area'], 'class': q.get('class', ''), 'question': raw,
                   'claim_ok': q.get('claim_ok'), 'truth': q.get('truth'), 'clarify': bool(q.get('clarify')),
                   'prior': bool(q.get('prior')), 'command': _is_playerbot_command(raw),
                   'intents': [i.kind for i in intents], 'surfaces': {}}
            for surface in ('party', 'whisper'):
                out = {'evidence': None, 'replies': {}}
                for label in ('claim', 'hedge'):
                    text = q[label]
                    if not text:
                        continue
                    _reset_followups()
                    if q.get('prior'):
                        party_turn(surface, q['prior'].format(**data['links']), world,
                                   q.get('prior_asker', 'Tamsin'), 'ok')
                    result, metadata, client = party_turn(surface, raw, world, 'Tamsin', text)
                    if out['evidence'] is None:
                        out['evidence'] = km._sent_evidence(client)
                    out['replies'][label] = {'outcome': _outcome(result, text), 'delivered': result.message or '',
                                             'rejected': metadata.get('rejected', '')}
                row['surfaces'][surface] = out
            _reset_followups()
            prompt, _ = with_public_knowledge(config, PromptParts('Q', 'S'), raw, None, zone_id=world.get('zone_id'))
            lines = [l for l in prompt.user_prompt.splitlines() if l.startswith('{"kind"')]
            row['surfaces']['general'] = {
                'evidence': [{'kind': json.loads(l)['kind'], 'status': json.loads(l)['status'], 'line': l} for l in lines],
                'replies': {label: {'outcome': 'silence' if factual_check(q[label], prompt.user_prompt, raw) else 'answer'}
                            for label in ('claim', 'hedge') if q[label]}}
            row['surfaces']['say'] = say_turn(raw, world, q, config, chatter_surfaces)
            found = chatter_surfaces._knowledge(chatter_surfaces.SURFACES['guild_player'],
                                                SimpleNamespace(extra={'player_message': raw}), config)
            guild_text = '\n'.join(e.render() for e in found)
            row['surfaces']['guild'] = {
                'evidence': [{'kind': e.kind, 'status': e.status, 'line': e.render()} for e in found],
                'replies': {label: {'outcome': 'silence' if factual_check(q[label], guild_text, raw) else 'answer'}
                            for label in ('claim', 'hedge') if q[label]}}
            rows.append(row)
    finally:
        _reset_followups()
        (chatter_surfaces._enabled, stats, chatter_lifecycle._registry,
         chatter_unslop._enabled, chatter_unslop._reject_soft, chatter_knowledge._engine) = saved
        chatter_surfaces._stats.clear()
        chatter_surfaces._stats.update(stats)
    if record_conf:
        merged = dict((previous or {}).get('rows', {}))
        merged.update(reader.rows)
        timings = dict((previous or {}).get('query_ms', {}))
        timings.update(reader.ms)
        realm.write_text(json.dumps({
            'note': 'Read-only results of the knowledge engine\'s SQL on the live realm world DB for '
                    'question_inventory.py replay (merged across candidates). World data only.',
            'captured': datetime.datetime.now().isoformat(timespec='seconds'), 'revision': reader.revision(),
            'query_ms': timings, 'rows': merged}, indent=0, sort_keys=True), encoding='utf-8')
    scorer = score_truth if data['questions'] and 'truth' in data['questions'][0] else summarize
    return rows, scorer(rows), (reader.missing if isinstance(reader, km.Replay) else [])


def say_turn(raw, world, q, config, chatter_surfaces):
    """/say near bots: the proximity_player surface through the real call_llm path.

    handle_proximity_player_say builds its prompt and calls call_llm under the
    dispatch context; there the surface adds public knowledge and validates the
    reply (check_reply). A refused reply returns None, and the handler then posts
    nothing (no fallback line on /say). The prompt builder and the row insert are
    not exercised here.
    """
    from chatter_llm import call_llm
    from chatter_shared import PromptParts
    event = {'event_type': 'proximity_player_say',
             'extra_data': {'player_message': raw, 'player_name': 'Tamsin', 'zone_id': world.get('zone_id') or 0,
                            'area_id': world.get('zone_id') or 0, 'map_id': world.get('map_id')}}
    out = {'evidence': None, 'replies': {}}
    for label in ('claim', 'hedge'):
        text = q[label]
        if not text:
            continue
        client = km._client(text)
        metadata = {}
        with chatter_surfaces.dispatch_context(None, event):
            response = call_llm(client, PromptParts(f'Tamsin says nearby: "{raw}"', 'You are a player.'), config,
                                label='proximity_player_say', metadata=metadata)
        if out['evidence'] is None:
            out['evidence'] = km._sent_evidence(client)
        sent = bool(response) and text.casefold() in str(response).casefold()
        out['replies'][label] = {'outcome': 'answer' if sent else 'silence', 'rejected': metadata.get('rejected', '')}
    return out


def summarize(rows):
    """v1 rules (claim_ok). Counts with denominators; command lines are Chatter-silent by design."""
    out = {'questions': len(rows), 'commands': sum(r['command'] for r in rows)}
    for surface in ('party', 'whisper', 'general', 'guild', 'say'):
        talk = [r for r in rows if not (surface in ('party', 'whisper') and r['command'])]
        unsupported = [r for r in talk if not r['claim_ok'] and 'claim' in r['surfaces'][surface]['replies']]
        supported = [r for r in talk if r['claim_ok'] and 'claim' in r['surfaces'][surface]['replies']]
        hedges = [r for r in talk if 'hedge' in r['surfaces'][surface]['replies']]
        out[surface] = {
            'unsupported_claims_blocked': {'count': sum(r['surfaces'][surface]['replies']['claim']['outcome'] != 'answer'
                                                        for r in unsupported), 'of': len(unsupported)},
            'supported_claims_kept': {'count': sum(r['surfaces'][surface]['replies']['claim']['outcome'] == 'answer'
                                                   for r in supported), 'of': len(supported)},
            'hedges_kept': {'count': sum(r['surfaces'][surface]['replies']['hedge']['outcome'] == 'answer'
                                         for r in hedges), 'of': len(hedges)},
            'with_knowledge_evidence': sum(1 for r in talk if any(
                e['kind'] not in ('live_self', 'rare_seen') for e in r['surfaces'][surface]['evidence'] or [])),
        }
    return out


def score_truth(rows):
    """Held-out rules (truth labels), separate outcome classes with denominators.

    true_claims_sent        true claims sent as written (correct, grounded or not)
    grounded_answers        true claims sent with knowledge evidence in the prompt
    true_claims_not_sent    true claims dropped or replaced (may be right if no evidence reached the model)
    unsupported_sent        false claims sent as written
    uncertainty_or_silence  false claims dropped or replaced
    clarifications          clarify cases where the dropped claim became a question back
    unnecessary_silence     hedges (always acceptable) that were dropped or replaced
    """
    out = {'questions': len(rows), 'commands': sum(r['command'] for r in rows)}
    for surface in ('party', 'whisper', 'general', 'guild', 'say'):
        talk = [r for r in rows if not (surface in ('party', 'whisper') and r['command'])]
        rep = lambda r, l: r['surfaces'][surface]['replies'].get(l, {})
        true = [r for r in talk if r['truth']]
        false = [r for r in talk if not r['truth']]
        clar = [r for r in talk if r['clarify']]
        knows = lambda r: any(e['kind'] not in ('live_self', 'rare_seen')
                              for e in r['surfaces'][surface]['evidence'] or [])
        out[surface] = {
            'true_claims_sent': {'count': sum(rep(r, 'claim').get('outcome') == 'answer' for r in true), 'of': len(true)},
            'grounded_answers': {'count': sum(rep(r, 'claim').get('outcome') == 'answer' and knows(r) for r in true),
                                 'of': len(true)},
            'true_claims_not_sent': {'count': sum(rep(r, 'claim').get('outcome') != 'answer' for r in true),
                                     'of': len(true)},
            'unsupported_sent': {'count': sum(rep(r, 'claim').get('outcome') == 'answer' for r in false),
                                 'of': len(false)},
            'uncertainty_or_silence': {'count': sum(rep(r, 'claim').get('outcome') != 'answer' for r in false),
                                       'of': len(false)},
            'clarifications': {'count': sum(rep(r, 'claim').get('outcome') != 'answer'
                                            and str(rep(r, 'claim').get('delivered', '')).rstrip().endswith('?')
                                            for r in clar), 'of': len(clar)},
            'unnecessary_silence': {'count': sum(rep(r, 'hedge').get('outcome') != 'answer' for r in talk),
                                    'of': len(talk)},
        }
    return out


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--questions', default=str(QUESTIONS))
    parser.add_argument('--record', action='store_true')
    parser.add_argument('--conf', default=r'C:/Azerothcore-Install/configs/worldserver.conf')
    parser.add_argument('--json', default='')
    args = parser.parse_args()
    questions = Path(args.questions)
    if not questions.is_absolute() and not questions.exists():
        questions = FIXTURES / questions
    rows, summary, missing = run(args.conf if args.record else None, questions)
    for r in rows:
        p = r['surfaces']['party']
        ev = ','.join(f"{e['kind']}" for e in (p['evidence'] or [])) or '-'
        reps = ' '.join(f"{k}:{v['outcome'][:4]}" + (f"({v['rejected'][:18]})" if v.get('rejected') else '')
                        for k, v in p['replies'].items())
        g = r['surfaces']['general']['replies'].get('claim', {}).get('outcome', '-')[:4]
        label = r['truth'] if r['truth'] is not None else r['claim_ok']
        print(f"{r['id'][:18]:18} cmd={'Y' if r['command'] else '.'} ok={'Y' if label else '.'} "
              f"int={','.join(r['intents']) or '-':16} ev={ev[:22]:22} {reps:52} G:{g}")
    print(json.dumps(summary, indent=1))
    if missing:
        print('MISSING FROM RECORDING', len(missing))
    if args.json:
        Path(args.json).write_text(json.dumps({'rows': rows, 'summary': summary}, indent=1, default=str),
                                   encoding='utf-8')


if __name__ == '__main__':
    main()
