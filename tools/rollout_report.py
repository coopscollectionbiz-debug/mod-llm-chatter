#!/usr/bin/env python3
"""Offline rollout report over the Chatter evaluation log (no network, no database).

Reads ``chatter-eval-YYYYMMDD.jsonl[.gz]`` files written by ``chatter_evallog``
and reports, by surface, what happened between a claimed event and chat.

Units (each metric names what it counts):
  events            ``event`` records: one per event the bridge claimed (schema 2+).
  generations       ``gen`` records: one per call_llm that reached the provider.
  provider requests HTTP attempts: ``metadata.provider_attempts`` per generation
                    (compatibility retries included); 1 when the field is absent.
  lines             ``line`` records: chat lines the bridge tried to queue.
  queued replies    lines with status 'queued' (have a message id).
  outcomes          ``outcome`` records: the fate of a queued reply.

Outcome categories for queued replies:
  delivered               sent (no drop reason).
  expired                 the worldserver refused it after its deadline.
  suppressed_intentional  dropped by policy: newer_human_activity, recent_human_activity,
                          audience_changed, claim_no_longer_true, feature_disabled, ...
  failed                  could not be sent (speaker unavailable, empty, invalid, ...).
  unknown                 the row vanished (row_missing) or never resolved, or the reason is
                          not recognised (shown verbatim).
  unresolved              queued, assessable, but no outcome record in the files read.
  pending_at_window_end   queued within --grace of --until: too recent to assess.

On-time delivery rate (reactive surfaces with deadlines), unit = queued replies:
  numerator   delivered with a non-negative deadline margin (database clock).
  denominator delivered + expired + failed among assessable queued replies.
  Intentional suppression, unknown and unresolved are shown beside it, never dropped.

Answered by human (Party and General): a newer human line resolved the pending
question (a yes/no answer, a statement sharing its topic words, or the asker
withdrawing it); counted as ``answered_by_human``. An unrelated aside no longer
cancels a Party or General reply to a question.

Newer human activity: Guild and non-question Party/General turns stay
content-blind (any newer human line cancels a pending reply), so
``newer_human_activity`` is counted apart from
failures and outside the on-time denominator, and the report gives the on-time
rate if every such reply would have missed or would have been on time.

Precache rows (unit = cache rows): used (consumed by the worldserver; client
receipt is not observed), expired_observed, missing_after_ttl (likely but
inferred expiry), missing_before_ttl (unknown fate), still_ready, unresolved
(no outcome: tracking lost), pending_at_window_end, other_status. Observed
utilisation = used / (used + expired_observed); bounds over all resolved rows
count missing rows as unused (lower) and used (upper). Only expired_observed
cost is confirmed waste.

Timing: provider latency is ``gen.duration_ms``. Event-to-delivery time comes only
from outcome fields the database computed on one clock (schema 2); without them it
is 'unavailable'. Record timestamps from different clocks are never subtracted.

Duplicates (the same gen, line, outcome or event record seen twice, e.g. a file
copied twice) are counted once and reported. Malformed and truncated lines are
skipped and counted. Records older than schema 2 lack events, decisions, timing
and cache links: those sections say 'unavailable'. Sampling: generation-linked
records follow ``EvalLog.SamplePercent`` (reported); event and decision records
are not sampled. Counts are never scaled up.

Usage:
  python tools/rollout_report.py --dir <eval log dir> [--since ISO] [--until ISO]
         [--grace-minutes 120] [--prices prices.json] [--reviewed reviewed.json] [--json out.json]
  --reviewed: [{"message_id": 123, "useful": true}, ...] from a human review; enables
  cost per useful delivered reply for exactly that set.
"""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import json
from pathlib import Path
import re
import statistics
import sys

# USD per 1M tokens, standard tier. Provenance: OpenAI pricing page, checked 2026-11-28.
PRICES = {'gpt-6-luna': (0.10, 0.50), 'gpt-4o-mini': (0.15, 0.60)}
PRICE_SOURCE = 'OpenAI pricing page, checked 2026-11-28 (override with --prices)'

REACTIVE_SURFACES = {'party_reactive', 'whisper', 'general_reactive', 'party_player_conv', 'guild_player',
                     'proximity_player'}
INTENTIONAL = {
    'superseded_by_human': 'newer_human_activity',
    # Party: a newer human line answered the question (content-aware; redundant reply).
    'answered_by_human': 'answered_by_human',
    'guild_superseded_by_human': 'newer_human_activity',
    # The same guild player spoke again before the bot's reply to the earlier turn.
    'guild_superseded_turn': 'newer_human_activity',
    'general_ambient_audience_busy': 'recent_human_activity',
    'party_idle_audience_busy': 'recent_human_activity',
    'party_idle_in_combat': 'party_in_combat',
    'stale_party_audience': 'audience_changed', 'stale_general_audience': 'audience_changed',
    'stale_whisper_audience': 'audience_changed', 'general_party_relay_disabled': 'feature_disabled',
    'general_disabled': 'feature_disabled', 'group_chatter_disabled': 'feature_disabled',
    'proximity_chatter_disabled': 'feature_disabled', 'boss_dialogue_disabled': 'feature_disabled',
    'guild_chatter_disabled': 'feature_disabled', 'cancelled_after_directed_drop': 'conversation_cancelled',
    # /say: ambient chatter held while a player's /say question has its one responder.
    'say_turn_hold': 'recent_human_activity',
    # LLMChatter.NPCSpeech.Enable = 0: a queued NPC line is never sent.
    'npc_speech_disabled': 'feature_disabled',
}
FAILED = {'speaker_unavailable', 'reactive_participant_unavailable', 'empty_reactive_reply', 'invalid_emote',
          'reactive_speaker_cannot_use_channel', 'unscoped_reactive_reply', 'anchor_player_invalid',
          'speaker_ineligible', 'npc_speaker_unavailable', 'boss_speaker_unavailable', 'bg_emote_blocked'}
UNKNOWN = {'row_missing', 'never_delivered'}
# chatter_trace uses short surface names; map them onto the event surfaces.
TRACE_SURFACE = {'party': 'party_reactive', 'general': 'general_reactive', 'whisper': 'whisper',
                 'guild': 'guild_player'}
RAW_JSON = re.compile(r'"(?:emote|action|message)"\s*:|^\s*\{')
LINE_SUPPRESSED = {'not_admitted', 'duplicate', 'repeat', 'stale'}


def classify_drop(reason):
    reason = reason or ''
    if not reason:
        return 'delivered', ''
    if 'expired' in reason:
        return 'expired', reason
    if reason in INTENTIONAL:
        return 'suppressed_intentional', INTENTIONAL[reason]
    if reason.startswith('claim_') or reason.endswith('_no_longer_true') or reason.startswith('claim'):
        return 'suppressed_intentional', 'claim_no_longer_true'
    if reason in FAILED:
        return 'failed', reason
    if reason in UNKNOWN:
        return 'unknown', reason
    return 'unknown', f'unrecognised:{reason}'


def parse_ts(text):
    try:
        value = datetime.fromisoformat(str(text).replace('Z', '+00:00'))
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def iter_files(paths):
    for path in paths:
        path = Path(path)
        if path.is_dir():
            yield from sorted(path.glob('chatter-eval-*.jsonl*'))
        elif path.exists():
            yield path


def read_records(paths, health):
    for path in iter_files(paths):
        opener = gzip.open if path.suffix == '.gz' else open
        try:
            with opener(path, 'rt', encoding='utf-8', errors='replace') as handle:
                for raw in handle:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        record = json.loads(raw)
                    except ValueError:
                        health['malformed_lines'] += 1
                        continue
                    if isinstance(record, dict) and record.get('type'):
                        yield record
                    else:
                        health['malformed_lines'] += 1
        except (EOFError, OSError, gzip.BadGzipFile):
            health['truncated_files'] += 1
        health['files'] += 1


def dedupe_key(record):
    kind = record['type']
    if kind == 'gen':
        return (kind, record.get('gen_id'))
    if kind == 'line':
        if record.get('message_id'):
            return (kind, record.get('message_id'))
        body = json.dumps([record.get('gen_id'), record.get('event_id'), record.get('sequence'),
                           record.get('status'), record.get('final'), record.get('ts')], default=str)
        return (kind, hashlib.sha256(body.encode()).hexdigest())
    if kind in ('outcome',):
        return (kind, record.get('message_id'))
    if kind in ('cache', 'cache_outcome'):
        return (kind, record.get('cache_id'))
    if kind == 'event':
        return (kind, record.get('session'), record.get('event_id'), record.get('status'))
    if kind == 'session':
        return (kind, record.get('session'))
    return (kind, hashlib.sha256(json.dumps(record, sort_keys=True, default=str).encode()).hexdigest())


def pct(values, q):
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    return values[min(len(values) - 1, int(round(q * (len(values) - 1))))]


def rate(num, den):
    return None if not den else round(num / den, 4)


def load(paths, since=None, until=None):
    health = Counter()
    seen = set()
    data = defaultdict(list)
    for record in read_records(paths, health):
        key = dedupe_key(record)
        if key in seen:
            health['duplicates'] += 1
            continue
        seen.add(key)
        ts = parse_ts(record.get('ts'))
        record['_ts'] = ts
        if record['type'] not in ('outcome', 'cache_outcome'):
            # Outcomes are read wherever they fall: a reply queued inside the window may
            # resolve after it. Everything else must fall inside [since, until].
            if ts is None:
                health['missing_timestamp'] += 1
                continue
            if (since and ts < since) or (until and ts > until):
                health['outside_window'] += 1
                continue
        health[f"schema_v{record.get('v', 1)}"] += 1
        data[record['type']].append(record)
    return data, health


def build(data, health, until=None, grace=timedelta(minutes=120), prices=None, reviewed=None):
    prices = prices or PRICES
    gens = {g['gen_id']: g for g in data['gen'] if g.get('gen_id')}
    outcomes = {o['message_id']: o for o in data['outcome'] if o.get('message_id')}
    events = data['event']
    report = {'window': {}, 'health': dict(health), 'pricing': PRICE_SOURCE, 'surfaces': {}, 'totals': {}}
    sessions = data['session']
    report['sampling'] = sorted({s.get('sample_percent') for s in sessions if s.get('sample_percent') is not None})
    has_v2 = any(r.get('v', 1) >= 2 for kind in ('gen', 'line', 'outcome', 'event') for r in data[kind])
    report['schema'] = 'v2' if has_v2 else 'v1 (events, decisions, timing and cache links unavailable)'

    def gen_cost(gen):
        meta = gen.get('metadata') or {}
        try:
            tin, tout = int(meta['tokens_in']), int(meta['tokens_out'])
        except (KeyError, TypeError, ValueError):
            return None
        price = prices.get(str(gen.get('model') or ''))
        if price is None:
            return None
        return (tin * price[0] + tout * price[1]) / 1_000_000

    def attempts(gen):
        try:
            return int((gen.get('metadata') or {}).get('provider_attempts') or 1)
        except (TypeError, ValueError):
            return 1

    surfaces = defaultdict(lambda: defaultdict(Counter))
    timing = defaultdict(lambda: defaultdict(list))
    cost = defaultdict(lambda: {'known_usd': 0.0, 'known_gens': 0, 'gens': 0, 'known_requests': 0})
    for gen in gens.values():
        surface = gen.get('surface') or 'unknown'
        s = surfaces[surface]
        s['generations']['total'] += 1
        s['provider_requests']['total'] += attempts(gen)
        if attempts(gen) > 1:
            s['provider_requests']['retried_generations'] += 1
        if gen.get('failed'):
            s['generations']['failed'] += 1
        elif not str(gen.get('response') or '').strip():
            s['generations']['empty'] += 1
        if gen.get('guard'):
            s['generations']['discarded_by_guard'] += 1
            s['guards'][gen['guard']] += 1
        timing[surface]['provider_ms'].append(gen.get('duration_ms'))
        c = gen_cost(gen)
        cost[surface]['gens'] += 1
        if c is not None:
            cost[surface]['known_usd'] += c
            cost[surface]['known_gens'] += 1
            cost[surface]['known_requests'] += attempts(gen)

    for event in events:
        s = surfaces[event.get('surface') or 'unknown']
        s['events'][event.get('status', 'unknown')] += 1
        if event.get('status') == 'suppressed':
            s['suppression_reasons'][event.get('reason') or 'unspecified'] += 1
    for decision in data['decision']:
        name = decision.get('surface') or 'unknown'
        s = surfaces[TRACE_SURFACE.get(name, name)]
        if decision.get('decision') == 'silent':
            s['suppression_reasons'][f"social_{decision.get('reason') or 'unspecified'}"] += 1

    delivered_cost = defaultdict(float)
    delivered_lines_for_cost = Counter()
    lines_by_gen = Counter(l.get('gen_id') for l in data['line'] if l.get('status') == 'queued' and l.get('gen_id'))
    raw_json = 0
    redacted_delivered = 0
    reviewed_ids = {int(r['message_id']): bool(r.get('useful')) for r in (reviewed or [])
                    if r.get('message_id') is not None}
    reviewed_cost, reviewed_useful, reviewed_delivered = 0.0, 0, 0
    for line in data['line']:
        gen = gens.get(line.get('gen_id'))
        surface = (gen.get('surface') if gen else None) or 'unlinked'
        s = surfaces[surface]
        s['lines']['total'] += 1
        status = line.get('status') or 'unknown'
        if status != 'queued':
            kind = 'failed' if ('error' in status or 'fail' in status) else 'suppressed_intentional'
            s['lines'][f'not_queued_{kind}'] += 1
            s['line_reasons'][status] += 1
            continue
        s['queued']['total'] += 1
        if not line.get('gen_id'):
            s['linkage']['queued_without_gen'] += 1
        ts = line.get('_ts')
        mid = line.get('message_id')
        outcome = outcomes.get(mid)
        if until and ts and ts > until - grace and outcome is None:
            s['queued']['pending_at_window_end'] += 1
            continue
        if outcome is None:
            s['queued']['unresolved'] += 1
            continue
        category, label = classify_drop(outcome.get('drop_reason') if not outcome.get('delivered') else '')
        if not outcome.get('delivered') and not outcome.get('drop_reason'):
            category, label = 'unknown', 'no_reason'
        s['queued'][category] += 1
        if label:
            s['drop_labels'][f'{category}:{label}'] += 1
        margin = outcome.get('deadline_margin_ms')
        if category == 'delivered':
            if outcome.get('event_to_delivery_ms') is not None:
                timing[surface]['event_to_delivery_ms'].append(outcome['event_to_delivery_ms'])
            if margin is None:
                s['linkage']['delivered_without_timing'] += 1
            elif margin < 0:
                s['queued']['delivered_after_deadline'] += 1
            else:
                s['queued']['delivered_on_time'] += 1
            if line.get('redacted'):
                redacted_delivered += 1
            elif RAW_JSON.search(str(line.get('final') or '')):
                raw_json += 1
                s['queued']['raw_json_delivered'] += 1
            c = gen_cost(gen) if gen else None
            if c is not None and lines_by_gen.get(line.get('gen_id')):
                share = c / lines_by_gen[line['gen_id']]
                delivered_cost[surface] += share
                delivered_lines_for_cost[surface] += 1
            if mid in reviewed_ids:
                reviewed_delivered += 1
                reviewed_useful += reviewed_ids[mid]
                if c is not None and lines_by_gen.get(line.get('gen_id')):
                    reviewed_cost += c / lines_by_gen[line['gen_id']]

    totals = Counter()
    for surface, s in sorted(surfaces.items()):
        q = s['queued']
        # Delivered replies without database timing cannot be judged on time: they sit
        # outside both counts and are shown separately.
        on_time_den = q['delivered_on_time'] + q['delivered_after_deadline'] + q['expired'] + q['failed']
        row = {k: dict(v) for k, v in s.items()}
        suppressed_by = {label.split(':', 1)[1]: n for label, n in s['drop_labels'].items()
                         if label.startswith('suppressed_intentional:')}
        newer = suppressed_by.get('newer_human_activity', 0)
        row['on_time'] = {
            'unit': 'queued replies (assessable)',
            'applies': surface in REACTIVE_SURFACES,
            'numerator_delivered_on_time': q['delivered_on_time'],
            'denominator_delivered_expired_failed': on_time_den,
            'denominator_states': ['delivered_on_time', 'delivered_after_deadline', 'expired', 'failed'],
            'rate': rate(q['delivered_on_time'], on_time_den) if on_time_den else 'unavailable',
            'shown_separately': {'suppressed_intentional': q['suppressed_intentional'],
                                 'suppressed_by_reason': suppressed_by,
                                 'unknown': q['unknown'],
                                 'unresolved': q['unresolved'], 'pending_at_window_end': q['pending_at_window_end'],
                                 'delivered_without_timing': s['linkage']['delivered_without_timing']},
            # Suppression is content-blind: an unrelated aside also cancels a pending
            # reply, which then leaves the denominator. If those replies would have
            # been late, excluding them flatters the rate; the bounds show how much.
            'newer_human_activity_sensitivity': ({
                'count': newer,
                'rate_if_all_would_have_missed': rate(q['delivered_on_time'], on_time_den + newer),
                'rate_if_all_would_have_been_on_time': rate(q['delivered_on_time'] + newer, on_time_den + newer),
            } if newer and (on_time_den + newer) else 'none in window'),
        }
        t = timing[surface]
        row['latency'] = {
            'provider_ms': {'unit': 'generations', 'n': len([v for v in t['provider_ms'] if v is not None]),
                            'p50': pct(t['provider_ms'], 0.5), 'p95': pct(t['provider_ms'], 0.95)},
            'event_to_delivery_ms': ({'unit': 'delivered replies with database timing',
                                      'n': len(t['event_to_delivery_ms']),
                                      'p50': pct(t['event_to_delivery_ms'], 0.5),
                                      'p95': pct(t['event_to_delivery_ms'], 0.95)}
                                     if t['event_to_delivery_ms'] else 'unavailable'),
        }
        c = cost[surface]
        row['cost'] = {
            'usd_known': round(c['known_usd'], 6), 'generations_with_usage': c['known_gens'],
            'generations': c['gens'],
            'usd_per_provider_request': (round(c['known_usd'] / c['known_requests'], 8)
                                         if c['known_requests'] else 'unavailable'),
            'usage_coverage': f"{c['known_gens']}/{c['gens']} generations",
            'usd_per_delivered_reply_proxy': (round(delivered_cost[surface] / delivered_lines_for_cost[surface], 8)
                                              if delivered_lines_for_cost[surface] else 'unavailable'),
            'note': 'delivered is a proxy for useful; attribution splits a generation evenly over its queued lines',
        }
        report['surfaces'][surface] = row
        for group in ('generations', 'provider_requests', 'queued', 'lines', 'events'):
            for k, v in s[group].items():
                totals[f'{group}.{k}'] += v
    report['totals'] = dict(totals)
    report['raw_json_in_delivered_lines'] = {'count': raw_json, 'unit': 'delivered queued lines with visible text',
                                             'excluded_redacted_whispers': redacted_delivered}
    report['delivered_after_deadline'] = totals['queued.delivered_after_deadline']
    report['linkage'] = {
        'generations': len(gens),
        'queued_lines': totals['queued.total'],
        'queued_with_outcome': sum(1 for l in data['line'] if l.get('status') == 'queued'
                                   and l.get('message_id') in outcomes),
        'outcomes_without_line': len(set(outcomes) - {l.get('message_id') for l in data['line']}),
        # A generation whose queued line reached a terminal delivery outcome: the chain the
        # canary metrics need (gen -> line -> outcome).
        'generation_to_terminal_outcome': len({l.get('gen_id') for l in data['line']
                                               if l.get('status') == 'queued' and l.get('gen_id') in gens
                                               and l.get('message_id') in outcomes}),
        'event_records': len(events) or 'unavailable (schema v1)',
    }
    report['cost_per_useful_delivered_reply'] = (
        {'reviewed_delivered': reviewed_delivered, 'judged_useful': reviewed_useful,
         'usd_attributed': round(reviewed_cost, 6),
         'usd_per_useful': round(reviewed_cost / reviewed_useful, 8) if reviewed_useful else 'unavailable'}
        if reviewed_ids else 'unavailable (needs --reviewed from a human review)')
    report['precache'] = precache_section(data, gens, gen_cost, until=until, grace=grace)
    return report


# Harvester statuses (schema 2, including the names an earlier build wrote) to report states.
CACHE_FATE = {
    'used': 'used',
    'expired': 'expired_observed',
    'missing_after_ttl': 'missing_after_ttl', 'expired_purged': 'missing_after_ttl',
    'missing_before_ttl': 'missing_before_ttl', 'removed': 'missing_before_ttl',
    'still_ready': 'still_ready',
}
CACHE_STATES = ('used', 'expired_observed', 'missing_after_ttl', 'missing_before_ttl', 'still_ready',
                'unresolved', 'pending_at_window_end', 'other_status')
CACHE_STATE_MEANING = {
    'used': 'the worldserver consumed the row (marked used); proves consumption, not client receipt',
    'expired_observed': "the bridge saw hygiene's 'expired' status",
    'missing_after_ttl': 'vanished after its TTL: expiry is likely but inferred (disband, restart or cleanup also delete)',
    'missing_before_ttl': 'vanished before its TTL: disband, restart or a purge after use; fate unknown',
    'still_ready': "still 'ready' after 24 h of tracking",
    'unresolved': 'no outcome record (bridge restarted and lost tracking, or never harvested)',
    'pending_at_window_end': 'inserted within the grace period before --until',
    'other_status': 'an outcome status this report does not recognise',
}


def precache_section(data, gens, gen_cost, until=None, grace=timedelta(minutes=120)):
    pre = [g for g in gens.values() if g.get('label') == 'precache']
    known = [gen_cost(g) for g in pre]
    known_usd = sum(c for c in known if c is not None)
    section = {
        'unit': 'precache generations / cache rows',
        'generations': len(pre),
        'generations_with_usage': sum(1 for c in known if c is not None),
        'usd_known': round(known_usd, 6),
        'responses_distinct_ratio': None,
    }
    texts = [re.sub(r'[^a-z ]', '', str(g.get('response') or '').casefold()) for g in pre if g.get('response')]
    if texts:
        section['responses_distinct_ratio'] = round(len(set(texts)) / len(texts), 3)
        section['repetition_note'] = 'text similarity of generated responses; it measures repetition, not reuse'
    rows = {c['cache_id']: c for c in data['cache'] if c.get('cache_id')}
    fates = {c['cache_id']: c for c in data['cache_outcome'] if c.get('cache_id')}
    if not rows:
        section['per_row'] = ('unavailable: no cache records (schema v1). Smallest fix: log the inserted row id '
                              'with its gen_id and read row status before hygiene (implemented in schema 2).')
        return section
    states = Counter()
    state_of = {}
    for cid, row in rows.items():
        if cid in fates:
            raw = str(fates[cid].get('status') or '')
            state = CACHE_FATE.get(raw, 'other_status')
        elif until and row.get('_ts') and row['_ts'] > until - grace:
            state = 'pending_at_window_end'      # inserted too recently to have resolved
        else:
            state = 'unresolved'                 # tracking lost (bridge restart) or never harvested
        state_of[cid] = state
        states[state] += 1
    used = [fates[c] for c, s in state_of.items() if s == 'used']
    ages = [f.get('age_at_use_s') for f in used if f.get('age_at_use_s') is not None]
    # A generation's cost is split evenly over the rows it wrote.
    rows_per_gen = Counter(r.get('gen_id') for r in rows.values() if r.get('gen_id'))
    usd = Counter()
    priced = Counter()
    for cid, row in rows.items():
        gen = gens.get(row.get('gen_id'))
        c = gen_cost(gen) if gen else None
        if c is not None:
            usd[state_of[cid]] += c / rows_per_gen[row['gen_id']]
            priced[state_of[cid]] += 1
    s = states
    fate_known = s['used'] + s['expired_observed']
    resolved = fate_known + s['missing_after_ttl'] + s['missing_before_ttl']
    section.update({
        'rows_inserted': len(rows),
        'rows_linked_to_generation': sum(1 for r in rows.values() if r.get('gen_id')),
        'states': {k: s[k] for k in CACHE_STATES},
        'state_meaning': CACHE_STATE_MEANING,
        'outcome_coverage': {'rows_with_outcome': sum(1 for c in rows if c in fates), 'rows_inserted': len(rows)},
        'utilization': {
            'unit': 'cache rows; "used" means consumed by the worldserver (client receipt is not observed)',
            'observed': {'used': s['used'], 'denominator': fate_known,
                         'denominator_states': ['used', 'expired_observed'],
                         'rate': rate(s['used'], fate_known) if fate_known else 'unavailable'},
            'bounds_over_resolved': {
                'denominator': resolved,
                'denominator_states': ['used', 'expired_observed', 'missing_after_ttl', 'missing_before_ttl'],
                'lower': rate(s['used'], resolved) if resolved else 'unavailable',
                'upper': (rate(s['used'] + s['missing_after_ttl'] + s['missing_before_ttl'], resolved)
                          if resolved else 'unavailable'),
                'note': 'missing rows count as unused in the lower bound and as used in the upper bound',
            },
            'excluded_states': ['still_ready', 'unresolved', 'pending_at_window_end', 'other_status'],
        },
        'age_at_use_s': {'n': len(ages), 'p50': pct(ages, 0.5), 'p95': pct(ages, 0.95)} if ages else 'unavailable',
        'reuse_per_row': 'each row is consumed at most once by design (status ready -> used)',
        'cost_by_state': {
            'unit': 'USD attributed to cache rows (generation cost split over the rows it wrote)',
            'confirmed_unused': {'states': ['expired_observed'], 'usd': round(usd['expired_observed'], 6),
                                 'rows_priced': priced['expired_observed']},
            'likely_unused_inferred': {'states': ['missing_after_ttl'], 'usd': round(usd['missing_after_ttl'], 6),
                                       'rows_priced': priced['missing_after_ttl']},
            'unknown_fate': {'states': ['missing_before_ttl'], 'usd': round(usd['missing_before_ttl'], 6),
                             'rows_priced': priced['missing_before_ttl']},
            'consumed': {'states': ['used'], 'usd': round(usd['used'], 6), 'rows_priced': priced['used']},
            'not_assessed': {'states': ['still_ready', 'unresolved', 'pending_at_window_end', 'other_status'],
                             'usd': round(sum(usd[k] for k in ('still_ready', 'unresolved', 'pending_at_window_end',
                                                               'other_status')), 6)},
            'note': 'only confirmed_unused is observed waste; never add the other buckets to it',
        },
    })
    return section


def format_text(report):
    out = [f"Chatter rollout report  window={report['window']}  schema={report['schema']}",
           f"sampling={report['sampling'] or 'unknown'}%  pricing: {report['pricing']}",
           f"health: {report['health']}", f"linkage: {report['linkage']}", '']
    head = (f"{'surface':20}{'events':>8}{'gens':>6}{'reqs':>6}{'fail':>5}{'empty':>6}{'guard':>6}{'queued':>7}"
            f"{'deliv':>6}{'expir':>6}{'supp':>5}{'failed':>7}{'unkn':>5}{'unres':>6}{'pend':>5}  on-time")
    out.append(head)
    for surface, row in report['surfaces'].items():
        ev = sum((row.get('events') or {}).values())
        g = row.get('generations') or {}
        q = row.get('queued') or {}
        ot = row['on_time']
        on_time = (f"{ot['numerator_delivered_on_time']}/{ot['denominator_delivered_expired_failed']}"
                   if ot['applies'] else '-')
        out.append(f"{surface[:20]:20}{ev:8}{g.get('total', 0):6}{(row.get('provider_requests') or {}).get('total', 0):6}"
                   f"{g.get('failed', 0):5}{g.get('empty', 0):6}{g.get('discarded_by_guard', 0):6}{q.get('total', 0):7}"
                   f"{q.get('delivered', 0):6}{q.get('expired', 0):6}{q.get('suppressed_intentional', 0):5}"
                   f"{q.get('failed', 0):7}{q.get('unknown', 0):5}{q.get('unresolved', 0):6}"
                   f"{q.get('pending_at_window_end', 0):5}  {on_time}")
    out.append('')
    for surface, row in report['surfaces'].items():
        lat = row['latency']
        extras = []
        if row.get('suppression_reasons'):
            extras.append(f"suppressed: {row['suppression_reasons']}")
        if row.get('drop_labels'):
            extras.append(f"drops: {row['drop_labels']}")
        sens = row['on_time'].get('newer_human_activity_sensitivity')
        if isinstance(sens, dict):
            extras.append(f"on-time if the {sens['count']} newer_human_activity replies had missed/been on time: "
                          f"{sens['rate_if_all_would_have_missed']}/{sens['rate_if_all_would_have_been_on_time']}")
        out.append(f"{surface}: provider_ms p50/p95={lat['provider_ms']['p50']}/{lat['provider_ms']['p95']} "
                   f"(n={lat['provider_ms']['n']}); event_to_delivery_ms="
                   f"{lat['event_to_delivery_ms'] if isinstance(lat['event_to_delivery_ms'], str) else str(lat['event_to_delivery_ms']['p50']) + '/' + str(lat['event_to_delivery_ms']['p95']) + ' (n=' + str(lat['event_to_delivery_ms']['n']) + ')'}; "
                   f"usd/request={row['cost']['usd_per_provider_request']} ({row['cost']['usage_coverage']}) "
                   f"usd/delivered(proxy)="
                   f"{row['cost']['usd_per_delivered_reply_proxy']} {'; '.join(extras)}")
    out += ['', f"raw JSON in delivered lines: {report['raw_json_in_delivered_lines']}",
            f"delivered after deadline: {report['delivered_after_deadline']}",
            f"cost per useful delivered reply: {report['cost_per_useful_delivered_reply']}",
            f"precache: {report['precache']}"]
    return '\n'.join(out)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--dir', action='append', default=[], help='eval log directory or file (repeatable)')
    parser.add_argument('paths', nargs='*')
    parser.add_argument('--since', default='')
    parser.add_argument('--until', default='')
    parser.add_argument('--grace-minutes', type=float, default=120.0,
                        help='queued replies this close to --until are pending, not unresolved')
    parser.add_argument('--prices', default='', help='JSON {"model": [input_per_1M, output_per_1M]}')
    parser.add_argument('--reviewed', default='')
    parser.add_argument('--json', default='')
    parser.add_argument('--require-linked', action='store_true',
                        help='preflight: exit 3 unless at least one generation links to a terminal delivery outcome')
    args = parser.parse_args(argv)
    paths = args.dir + args.paths
    if not paths:
        parser.error('give --dir or files')
    since, until = parse_ts(args.since) if args.since else None, parse_ts(args.until) if args.until else None
    prices = dict(PRICES)
    if args.prices:
        prices.update({k: tuple(v) for k, v in json.loads(Path(args.prices).read_text()).items()})
    reviewed = json.loads(Path(args.reviewed).read_text()) if args.reviewed else None
    data, health = load(paths, since, until)
    if until is None:
        stamps = [r['_ts'] for kind in data for r in data[kind] if r.get('_ts')]
        until = max(stamps) if stamps else None
    report = build(data, health, until=until, grace=timedelta(minutes=args.grace_minutes), prices=prices,
                   reviewed=reviewed)
    report['window'] = {'since': args.since or 'first record', 'until': until.isoformat() if until else None,
                        'grace_minutes': args.grace_minutes}
    print(format_text(report))
    if args.json:
        Path(args.json).write_text(json.dumps(report, indent=2, default=str), encoding='utf-8')
    if args.require_linked:
        linked = report['linkage']['generation_to_terminal_outcome']
        if not linked:
            print('PREFLIGHT FAILED: no generation is linked to a terminal delivery outcome in this window '
                  '(is the evaluation log enabled and writing?)')
            return 3
        print(f'PREFLIGHT OK: {linked} generation(s) linked to a terminal delivery outcome')
    return 0


if __name__ == '__main__':
    sys.exit(main())
