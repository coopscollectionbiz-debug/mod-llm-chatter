"""Rollout observability: evaluation-log events, decisions, timing, cache links, offline report (offline)."""

from datetime import datetime, timedelta
import json
from pathlib import Path
import subprocess
import sys

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))

import chatter_evallog as ev  # noqa: E402
import rollout_report as rr  # noqa: E402

FIXTURE = TOOLS / 'tests' / 'fixtures' / 'evallog_rollout'


@pytest.fixture
def log(tmp_path):
    ev.configure({'LLMChatter.EvalLog.Enable': '1', 'LLMChatter.EvalLog.Dir': str(tmp_path),
                  'LLMChatter.EvalLog.Compress': '0'})
    yield tmp_path
    ev.shutdown()


def records(directory):
    ev.flush()
    out = []
    for path in sorted(Path(directory).glob('chatter-eval-*.jsonl')):
        out += [json.loads(l) for l in path.read_text(encoding='utf-8').splitlines() if l.strip()]
    return out


class FakeCursor:
    def __init__(self, db):
        self.db = db

    def execute(self, sql, params=()):
        self.db.queries.append(sql)
        if self.db.fail_timed and 'TIMESTAMPDIFF(MICROSECOND' in sql:
            raise RuntimeError('Unknown column e.expires_at')
        self.rows = [self.db.rows[i] for i in params if i in self.db.rows]

    def fetchall(self):
        return self.rows


class FakeDB:
    def __init__(self, rows, fail_timed=False):
        self.rows, self.fail_timed, self.queries = rows, fail_timed, []

    def cursor(self, dictionary=False):
        return FakeCursor(self)


# -- instrumentation --------------------------------------------------------------

def test_event_and_decision_records_are_content_free(log):
    with ev.scope(41, 'bot_group_player_msg'):
        ev.record_decision({'event_id': 41, 'surface': 'party', 'decision': 'silent',
                            'reason': 'conversation_moved_on', 'player_message': 'secret'})
    ev.record_event(event_id=41, event_type='bot_group_player_msg', status='declined')
    ev.record_event(event_id=42, event_type='group_idle_conv', status='suppressed',
                    reason='lifecycle_player_precedence')
    rows = records(log)
    decision = next(r for r in rows if r['type'] == 'decision')
    assert decision['reason'] == 'conversation_moved_on' and 'player_message' not in decision
    events = [r for r in rows if r['type'] == 'event']
    assert {e['status'] for e in events} == {'declined', 'suppressed'}
    assert all(e['v'] == 2 for e in events)


def test_outcome_harvest_records_database_clock_timing(log):
    with ev.scope(7, 'bot_group_player_msg'):
        ev.record_generation(label='group_player_msg', provider='openai', model='gpt-6-luna', temperature=0.8,
                             max_tokens=160, duration_ms=900, system_prompt='s', user_prompt='u',
                             response='{"message": "ok"}', failed=False)
        ev.record_line(raw='ok', final='ok', status='queued', message_id=55, channel='party')
    db = FakeDB({55: {'id': 55, 'delivered': 1, 'drop_reason': None, 'delivered_at': '2026-11-28 20:00:09',
                      'event_to_delivery_us': 6_000_000, 'deadline_margin_us': 6_000_000,
                      'deadline_us': 12_000_000}})
    assert ev.harvest_outcomes(db) == 1
    outcome = next(r for r in records(log) if r['type'] == 'outcome')
    assert outcome['event_to_delivery_ms'] == 6000 and outcome['deadline_margin_ms'] == 6000


def test_outcome_harvest_falls_back_on_an_old_schema(log, monkeypatch):
    monkeypatch.setattr(ev, '_timed_outcomes', True)
    ev.record_line(raw='ok', final='ok', status='queued', message_id=56, channel='party')
    db = FakeDB({56: {'id': 56, 'delivered': 1, 'drop_reason': 'superseded_by_human', 'delivered_at': ''}},
                fail_timed=True)
    assert ev.harvest_outcomes(db) == 1
    outcome = next(r for r in records(log) if r['type'] == 'outcome')
    assert outcome['drop_reason'] == 'superseded_by_human' and 'event_to_delivery_ms' not in outcome


def test_cache_rows_are_linked_and_their_fate_harvested(log):
    ev.record_generation(label='precache', provider='openai', model='gpt-6-luna', temperature=0.8, max_tokens=60,
                         duration_ms=700, system_prompt='s', user_prompt='u', response='need heals', failed=False)
    for cid in (1, 2, 3, 4):
        ev.record_cache(cache_id=cid, category='state_low_health', ttl_seconds=3600)
    db = FakeDB({1: {'id': 1, 'status': 'used', 'age_at_use_s': 420, 'ttl_s': 3600},
                 2: {'id': 2, 'status': 'expired', 'age_at_use_s': None, 'ttl_s': 3600},
                 4: {'id': 4, 'status': 'ready', 'age_at_use_s': None, 'ttl_s': 3600}})
    assert ev.harvest_cache(db) == 3          # row 4 stays tracked: still eligible
    rows = records(log)
    caches = [r for r in rows if r['type'] == 'cache']
    assert len(caches) == 4 and all(c['gen_id'] for c in caches)
    fates = {r['cache_id']: r for r in rows if r['type'] == 'cache_outcome'}
    assert fates[1]['status'] == 'used' and fates[1]['age_at_use_s'] == 420
    assert fates[2]['status'] == 'expired' and fates[3]['status'] == 'missing_before_ttl' and 4 not in fates


def test_a_missing_cache_row_is_never_reported_as_observed_expiry(log):
    ev.record_cache(cache_id=7, category='state_low_health', ttl_seconds=3600)
    ev.record_cache(cache_id=8, category='state_low_health', ttl_seconds=3600)
    inserted = ev._cache_tracked[7][1]
    ev._cache_tracked[8] = ev._cache_tracked[8][:1] + (inserted + 3000,) + ev._cache_tracked[8][2:]
    assert ev.harvest_cache(FakeDB({}), now=inserted + 3700) == 2
    fates = {r['cache_id']: r['status'] for r in records(log) if r['type'] == 'cache_outcome'}
    # 7 vanished after its TTL (likely, not confirmed, expiry); 8 before it (disband, restart: unknown).
    assert fates == {7: 'missing_after_ttl', 8: 'missing_before_ttl'}


def test_cache_insert_and_bridge_are_wired():
    cache = (TOOLS / 'chatter_cache.py').read_text(encoding='utf-8')
    assert 'record_cache(cache_id=getattr(cursor, \'lastrowid\', None)' in cache
    bridge = (TOOLS / 'llm_chatter_bridge.py').read_text(encoding='utf-8')
    assert bridge.index('harvest_outcomes(db)') < bridge.index('harvest_cache(db)')
    assert "status='handled' if handled else 'declined'" in bridge
    trace = (TOOLS / 'chatter_trace.py').read_text(encoding='utf-8')
    assert 'record_decision(fields)' in trace


def test_provider_attempts_are_counted_across_compatibility_retries():
    import llm_compat

    class Rejected(Exception):
        status_code = 400
        body = {'error': {'param': 'temperature', 'message': "Unsupported parameter: 'temperature'"}}

    calls = []

    def operation(**kwargs):
        calls.append(kwargs)
        if 'temperature' in kwargs:
            raise Rejected("Unsupported parameter: 'temperature'")
        return 'ok'
    llm_compat.reset_compatibility_cache()
    assert llm_compat.create_chat_completion(operation, {'model': 'gpt-6-luna', 'temperature': 0.8,
                                                        'messages': []}, 'openai', 'gpt-6-luna') == 'ok'
    assert llm_compat.last_attempt_count() == len(calls) == 2
    llm_compat.reset_compatibility_cache()


# -- current suppression policy: a human answer vs an unrelated aside --------------

def _row(name, guid, text, t, bot=False):
    return {'speaker_name': name, 'speaker_guid': guid, 'is_bot': bot, 'message': text,
            'created_at': datetime(2026, 11, 28, 20) + timedelta(seconds=t)}


@pytest.mark.parametrize('later,party_silent', [('inside the tower, ground floor', False),
                                                ('brb getting food', False),
                                                ('the arrow vendor is in the tower', True)])
def test_newer_human_line_policy_by_surface(later, party_silent):
    """Policy evidence for the canary.

    Party (before generation, and at delivery via PartyReplyDropReason) drops a
    reply to a question only when the newer line resolves it (here: shares two
    topic words). An unrelated aside keeps it, and so does a real answer with no
    shared words (a documented limitation). General stays content-blind
    (newer_human_activity, TurnSupersededBy on sequence numbers only).
    """
    import chatter_social
    bots = [{'bot_guid': 900001, 'bot_name': 'Aldric', 'role': 'healer'}]
    history = [_row('Tamsin', 800001, 'where is the arrow vendor?', 0), _row('Orvek', 800002, later, 3)]
    decision = chatter_social.decide_party('where is the arrow vendor?', bots, ['Orvek'], history, 800001)
    assert decision.respond is not party_silent
    if party_silent:
        assert decision.reason == 'answered_by_human'
    # General questions follow the same rule (gate 4).
    general = chatter_social.decide_general('where is the arrow vendor?', history, 800001)
    assert general.respond is not party_silent
    policy = (TOOLS.parent / 'src' / 'LLMChatterDeliveryPolicy.h').read_text(encoding='utf-8').replace('\r\n', '\n')
    body = policy[policy.index('inline bool TurnSupersededBy'):]
    body = body[:body.index('\n}\n')]
    assert 'message' not in body.casefold() and 'latestHumanSeq > seq' in body  # sequence only, no content

# -- offline report ---------------------------------------------------------------

@pytest.fixture
def report():
    data, health = rr.load([FIXTURE], None, rr.parse_ts('2026-11-28T21:00:00+00:00'))
    return rr.build(data, health, until=rr.parse_ts('2026-11-28T21:00:00+00:00'), grace=timedelta(minutes=10))


def test_report_counts_each_outcome_category_with_its_unit(report):
    party = report['surfaces']['party_reactive']
    q = party['queued']
    assert q['delivered'] == 2 and q['expired'] == 1 and q['failed'] == 1 and q['unknown'] == 1
    assert q['suppressed_intentional'] == 1 and q['unresolved'] == 1 and q['pending_at_window_end'] == 1
    assert party['drop_labels']['suppressed_intentional:newer_human_activity'] == 1  # not "answered"
    on_time = party['on_time']
    # Old-schema delivery without timing sits outside both counts and is shown separately.
    assert on_time['numerator_delivered_on_time'] == 1 and on_time['denominator_delivered_expired_failed'] == 3
    assert on_time['shown_separately']['delivered_without_timing'] == 1
    assert on_time['shown_separately']['suppressed_intentional'] == 1


def test_report_keeps_provider_latency_apart_from_event_to_delivery(report):
    latency = report['surfaces']['party_reactive']['latency']
    assert latency['provider_ms']['n'] == 10 and latency['provider_ms']['p95'] == 4600
    assert latency['event_to_delivery_ms']['n'] == 1 and latency['event_to_delivery_ms']['p50'] == 5000
    assert report['surfaces']['precache']['latency']['event_to_delivery_ms'] == 'unavailable'


def test_report_exposes_health_linkage_and_rollout_checks(report):
    health = report['health']
    assert health['duplicates'] == 1 and health['malformed_lines'] == 1 and health['truncated_files'] == 1
    assert report['surfaces']['unlinked']['queued']['total'] == 1           # line without gen link stays visible
    assert report['raw_json_in_delivered_lines']['count'] == 1
    assert report['raw_json_in_delivered_lines']['excluded_redacted_whispers'] == 1
    assert report['delivered_after_deadline'] == 0
    assert report['surfaces']['party_reactive']['generations']['empty'] == 1
    assert report['surfaces']['party_reactive']['generations']['discarded_by_guard'] == 1
    assert report['surfaces']['party_reactive']['provider_requests']['retried_generations'] == 1
    assert report['cost_per_useful_delivered_reply'].startswith('unavailable')


def test_report_costs_state_coverage(report):
    cost = report['surfaces']['party_reactive']['cost']
    assert cost['usage_coverage'] == '9/10 generations'
    assert isinstance(cost['usd_per_provider_request'], float)
    assert 'proxy' in cost['note']


def test_report_precache_section_separates_fates(report):
    pre = report['precache']
    assert pre['generations'] == 3 and pre['rows_inserted'] == 11
    # Old harvester names (expired_purged, removed) map to the inferred / unknown states.
    assert pre['states'] == {'used': 1, 'expired_observed': 1, 'missing_after_ttl': 2, 'missing_before_ttl': 2,
                             'still_ready': 1, 'unresolved': 2, 'pending_at_window_end': 1, 'other_status': 1}
    assert pre['outcome_coverage'] == {'rows_with_outcome': 8, 'rows_inserted': 11}
    assert pre['age_at_use_s']['p50'] == 400
    assert 'not reuse' in pre['repetition_note']
    assert 'client receipt' in pre['state_meaning']['used']


def test_precache_utilization_never_treats_a_missing_row_as_observed(report):
    util = report['precache']['utilization']
    assert util['observed'] == {'used': 1, 'denominator': 2, 'denominator_states': ['used', 'expired_observed'],
                                'rate': 0.5}
    bounds = util['bounds_over_resolved']
    assert bounds['denominator'] == 6 and bounds['lower'] == pytest.approx(1 / 6, abs=1e-3)
    assert bounds['upper'] == pytest.approx(5 / 6, abs=1e-3)
    assert set(util['excluded_states']) == {'still_ready', 'unresolved', 'pending_at_window_end', 'other_status'}


def test_precache_cost_keeps_confirmed_waste_apart_from_inferred(report):
    cost = report['precache']['cost_by_state']
    gen_usd = 0.000093                          # each fixture precache generation
    assert cost['confirmed_unused']['usd'] == pytest.approx(gen_usd, abs=1e-6)          # 502, observed expired
    assert cost['likely_unused_inferred']['usd'] == pytest.approx(gen_usd / 2, abs=1e-6)  # 505 shares p1 with 501
    assert cost['unknown_fate']['usd'] == pytest.approx(gen_usd, abs=1e-6)              # 503 vanished before TTL
    assert cost['consumed']['usd'] == pytest.approx(gen_usd / 2, abs=1e-6)
    assert cost['confirmed_unused']['states'] == ['expired_observed']


def test_on_time_shows_newer_human_activity_apart_from_failures(report):
    ot = report['surfaces']['party_reactive']['on_time']
    assert ot['shown_separately']['suppressed_by_reason'] == {'newer_human_activity': 1}
    assert 'suppressed_intentional' not in ot['denominator_states']
    assert ot['shown_separately']['unresolved'] == 1 and ot['shown_separately']['pending_at_window_end'] == 1
    # A cancelled reply leaves the denominator; the bounds show how far that can move the rate.
    sens = ot['newer_human_activity_sensitivity']
    assert ot['rate'] == pytest.approx(1 / 3, abs=1e-3)
    assert sens == {'count': 1, 'rate_if_all_would_have_missed': 0.25, 'rate_if_all_would_have_been_on_time': 0.5}


def test_cost_per_useful_needs_a_reviewed_set(tmp_path):
    data, health = rr.load([FIXTURE], None, None)
    reviewed = [{'message_id': 101, 'useful': True}, {'message_id': 105, 'useful': False}]
    out = rr.build(data, health, until=rr.parse_ts('2026-11-28T21:00:00+00:00'), reviewed=reviewed)
    useful = out['cost_per_useful_delivered_reply']
    assert useful['reviewed_delivered'] == 2 and useful['judged_useful'] == 1 and useful['usd_per_useful'] > 0


def test_report_command_runs_and_writes_json(tmp_path):
    target = tmp_path / 'report.json'
    run = subprocess.run([sys.executable, str(TOOLS / 'rollout_report.py'), '--dir', str(FIXTURE),
                          '--until', '2026-11-28T21:00:00+00:00', '--grace-minutes', '10', '--json', str(target)],
                         capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    assert 'newer_human_activity' in run.stdout and json.loads(target.read_text())['schema'] == 'v2'
