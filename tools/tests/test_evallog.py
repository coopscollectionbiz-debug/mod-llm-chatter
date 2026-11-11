"""Evaluation log: generations linked to their lines and delivery outcomes."""

import gzip
import json
from pathlib import Path
import sys
from unittest.mock import MagicMock

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))

import chatter_evallog as evallog  # noqa: E402
import chatter_surfaces as surfaces  # noqa: E402
import evallog_report  # noqa: E402

ON = {'LLMChatter.Dialogue.Pipeline': '2', 'LLMChatter.Surfaces.Enable': '1', 'LLMChatter.ChatterMode': 'normal'}


@pytest.fixture
def log_dir(tmp_path):
    surfaces.configure(ON)
    evallog.configure({**ON, 'LLMChatter.EvalLog.Enable': '1', 'LLMChatter.EvalLog.Dir': str(tmp_path),
                       'LLMChatter.Provider': 'openai', 'LLMChatter.Model': 'gpt-4o-mini',
                       'LLMChatter.OpenAI.ApiKey': 'sk-secret-should-never-appear'})
    yield tmp_path
    evallog.shutdown()
    surfaces.configure({'LLMChatter.Surfaces.Enable': '0'})


def records(directory):
    evallog.flush()
    out = []
    for path in sorted(Path(directory).glob('chatter-eval-*.jsonl*')):
        opener = gzip.open if path.suffix == '.gz' else open
        with opener(path, 'rt', encoding='utf-8') as fh:
            out += [json.loads(line) for line in fh if line.strip()]
    return out


def gen(**kw):
    fields = dict(label='reactive_reply', provider='openai', model='gpt-4o-mini', temperature=0.85,
                  max_tokens=160, duration_ms=700, system_prompt='SYS', user_prompt='USER',
                  response='{"message": "on my way"}', failed=False)
    fields.update(kw)
    return evallog.record_generation(**fields)


def event(event_type='bot_group_player_msg', text='heals ready?'):
    return {'event_type': event_type, 'extra_data': {'player_message': text, 'group_id': 4, 'zone_id': 12}}


def test_disabled_is_a_no_op(tmp_path):
    evallog.configure({'LLMChatter.EvalLog.Enable': '0', 'LLMChatter.EvalLog.Dir': str(tmp_path)})
    assert gen() is None
    evallog.record_line(raw='x', final='x', status='queued', message_id=1)
    assert evallog.harvest_outcomes(MagicMock()) == 0
    assert not list(tmp_path.iterdir())


def test_generation_line_verdict_and_session_are_linked(log_dir):
    with surfaces.dispatch_context(None, event()), evallog.scope(55, 'bot_group_player_msg'):
        gen_id = gen(guard='', metadata={'zone_name': 'Elwynn', 'nested': {'skip': 1}})
        evallog.record_verdict(rejected='contradicts_low_power', fallback='mana sec')
        evallog.record_line(raw='mana sec', final='mana sec', status='queued', message_id=901,
                            channel='party', bot_guid=7, bot_name='Ash')
    rows = records(log_dir)
    kinds = [r['type'] for r in rows]
    assert kinds == ['session', 'gen', 'verdict', 'line']
    session, g, verdict, line = rows
    assert session['settings']['Model'] == 'gpt-4o-mini'
    assert 'sk-secret' not in json.dumps(rows)  # keys never logged
    assert g['gen_id'] == gen_id and g['session'] == session['session']
    assert g['event_id'] == 55 and g['surface'] == 'party_reactive' and g['player_message'] == 'heals ready?'
    assert g['context'] == {'group_id': 4, 'zone_id': 12}
    assert g['metadata'] == {'zone_name': 'Elwynn'}  # only plain values
    assert g['user_prompt'] == 'USER' and g['system_prompt'] == 'SYS'
    assert verdict['gen_id'] == gen_id and verdict['rejected'] == 'contradicts_low_power'
    assert line['gen_id'] == gen_id and line['message_id'] == 901 and line['event_id'] == 55


def test_whispers_are_redacted_but_measurable(log_dir):
    with surfaces.dispatch_context(None, event('bot_player_whisper', 'meet me at the inn')), \
            evallog.scope(9, 'bot_player_whisper'):
        gen(label='bot_player_whisper')
        evallog.record_line(raw='sure', final='sure', status='queued', message_id=5, channel='whisper')
    _, g, line = records(log_dir)
    assert g['redacted'] and g['user_prompt'] == g['response'] == g['player_message'] == '[redacted whisper]'
    assert g['duration_ms'] == 700 and line['final'] == '[redacted whisper]' and line['gen_id'] == g['gen_id']


def test_whispers_kept_when_redaction_off(tmp_path):
    evallog.configure({'LLMChatter.EvalLog.Enable': '1', 'LLMChatter.EvalLog.Dir': str(tmp_path),
                       'LLMChatter.EvalLog.RedactWhispers': '0'})
    try:
        with evallog.scope(1, 'bot_player_whisper'):
            gen(label='bot_player_whisper')
        assert records(tmp_path)[1]['response'] == '{"message": "on my way"}'
    finally:
        evallog.shutdown()


def test_unsampled_generation_takes_its_lines_with_it(tmp_path):
    evallog.configure({'LLMChatter.EvalLog.Enable': '1', 'LLMChatter.EvalLog.Dir': str(tmp_path),
                       'LLMChatter.EvalLog.SamplePercent': '0'})
    try:
        with evallog.scope(1, 'bot_group_player_msg'):
            assert gen() is None
            evallog.record_line(raw='x', final='x', status='queued', message_id=3)
        assert [r['type'] for r in records(tmp_path)] == ['session']
        assert evallog.stats()['unsampled'] == 1 and evallog.stats()['awaiting_outcome'] == 0
    finally:
        evallog.shutdown()


def test_lines_outside_a_scope_link_only_to_a_recent_generation(log_dir, monkeypatch):
    gen_id = gen(label='ambient_conv')
    assert evallog.current_gen() == gen_id
    with evallog.scope(2, 'bot_group_kill'):
        assert evallog.current_gen() is None  # a new event never inherits an old generation
    clock = [evallog.time.monotonic() + 600]
    monkeypatch.setattr(evallog.time, 'monotonic', lambda: clock[0])
    assert evallog.current_gen() is None


def test_insert_chat_message_records_each_fate(log_dir, monkeypatch):
    import chatter_db
    db = MagicMock()
    db.cursor.return_value.lastrowid = 42
    monkeypatch.setattr(chatter_db, 'has_claim_column', lambda _db: True)
    with surfaces.dispatch_context(None, {'event_type': 'proximity_conversation',
                                          'extra_data': {'zone_id': 1, 'area_id': 2}}), \
            evallog.scope(3, 'proximity_conversation'):
        gen_id = gen(label='proximity_conversation')
        chatter_db.insert_chat_message(db, 1, 'Aldric', 'Certainly! on my way — 2 min', channel='say')
        chatter_db.insert_chat_message(db, 2, 'Bryn', 'As an AI I enjoy this', channel='say', sequence=1)
    lines = [r for r in records(log_dir) if r['type'] == 'line']
    assert [line['status'] for line in lines] == ['queued', 'unslop.assistant_tell']
    queued = lines[0]
    assert queued['gen_id'] == gen_id and queued['message_id'] == 42
    assert queued['raw'] == 'Certainly! on my way — 2 min' and queued['final'] == 'on my way, 2 min'
    assert queued['fixes']


def test_call_llm_records_prompt_response_and_guard(log_dir, monkeypatch):
    import chatter_llm
    monkeypatch.setattr(chatter_llm, '_breaker', chatter_llm.CircuitBreaker())
    client = MagicMock()
    client.messages.create.return_value = MagicMock(content=[MagicMock(text='{"message": "im at 70% mana"}')])
    config = {**ON, 'LLMChatter.Provider': 'anthropic'}
    with evallog.scope(8, 'bot_group_combat'):
        assert chatter_llm.call_llm(client, 'You were hit.', config, label='reaction_combat') is None
    g = [r for r in records(log_dir) if r['type'] == 'gen'][0]
    assert g['guard'] == 'invented_self_stat' and g['response'] == '{"message": "im at 70% mana"}'
    assert 'You were hit.' in g['user_prompt'] and g['event_id'] == 8 and g['provider'] == 'anthropic'
    assert g['surface']  # known even without a dispatch context


class OutcomeDb:
    def __init__(self, rows):
        self.rows = rows

    def cursor(self, dictionary=False):
        cur = MagicMock()
        cur.execute.side_effect = lambda sql, ids: setattr(
            cur, '_ids', ids)
        cur.fetchall.side_effect = lambda: [r for r in self.rows if r['id'] in cur._ids]
        return cur


def test_outcomes_harvested_before_rows_are_pruned(log_dir):
    with evallog.scope(1, 'bot_group_player_msg'):
        gen()
        for mid in (1, 2, 3, 4):
            evallog.record_line(raw='x', final='x', status='queued', message_id=mid)
        evallog.record_line(raw='y', final='y', status='not_admitted')
    db = OutcomeDb([
        {'id': 1, 'delivered': 1, 'drop_reason': None, 'delivered_at': '2026-11-11 10:00:00'},
        {'id': 2, 'delivered': 1, 'drop_reason': 'stale_group', 'delivered_at': None},
        {'id': 3, 'delivered': 0, 'drop_reason': None, 'delivered_at': None},  # still waiting
    ])
    assert evallog.harvest_outcomes(db) == 3
    assert evallog.stats()['awaiting_outcome'] == 1
    out = {r['message_id']: r for r in records(log_dir) if r['type'] == 'outcome'}
    assert out[1]['delivered'] and not out[2]['delivered'] and out[2]['drop_reason'] == 'stale_group'
    assert out[4]['drop_reason'] == 'row_missing' and 3 not in out
    assert evallog.harvest_outcomes(db, now=evallog.time.monotonic() + 3 * 3600) == 1  # gives up
    assert evallog.harvest_outcomes(db) == 0


def test_writer_prunes_old_days_and_gzips_finished_ones(tmp_path):
    (tmp_path / 'chatter-eval-20200101.jsonl.gz').write_bytes(b'old')
    (tmp_path / 'chatter-eval-20991230.jsonl').write_text('{"type":"gen"}\n', encoding='utf-8')
    writer = evallog._Writer(tmp_path, retention_days=30)
    writer._prune('20991231')
    names = sorted(p.name for p in tmp_path.iterdir())
    assert names == ['chatter-eval-20991230.jsonl.gz']
    with gzip.open(tmp_path / names[0], 'rt', encoding='utf-8') as fh:
        assert fh.read() == '{"type":"gen"}\n'


def test_writer_size_cap_drops_oldest_days(tmp_path):
    for day in ('20991228', '20991229', '20991230'):
        (tmp_path / f'chatter-eval-{day}.jsonl.gz').write_bytes(b'x' * 700_000)
    writer = evallog._Writer(tmp_path, retention_days=30, max_total_mb=1)
    writer._prune('20991231')
    assert sorted(p.name for p in tmp_path.iterdir()) == ['chatter-eval-20991230.jsonl.gz']


def test_full_queue_drops_and_counts(log_dir, monkeypatch):
    import queue
    full = MagicMock()
    full.put_nowait.side_effect = queue.Full
    monkeypatch.setattr(evallog._writer, 'queue', full)
    before = evallog.stats()['dropped']
    gen()
    assert evallog.stats()['dropped'] == before + 1


def test_report_joins_and_summarises(log_dir, tmp_path_factory):
    with surfaces.dispatch_context(None, event()), evallog.scope(1, 'bot_group_player_msg'):
        gen()
        evallog.record_line(raw='a', final='on my way', status='queued', message_id=11, channel='party')
    with surfaces.dispatch_context(None, event()), evallog.scope(2, 'bot_group_player_msg'):
        gen(guard='ungrounded_source', response='{"message": "drops from gnolls"}')
    evallog.harvest_outcomes(OutcomeDb([{'id': 11, 'delivered': 1, 'drop_reason': None, 'delivered_at': ''}]))
    records(log_dir)
    gens, orphans, sessions = evallog_report.join(evallog_report.read_records(log_dir))
    assert len(gens) == 2 and not orphans and len(sessions) == 1
    joined = next(g for g in gens if g['lines'])
    assert joined['lines'][0]['outcome']['delivered'] and joined['settings']['Model'] == 'gpt-4o-mini'
    summary = evallog_report.summarise(gens)['party_reactive']
    assert summary['generations'] == 2 and summary['guard'] == {'ungrounded_source': 1}
    assert summary['delivered'] == 1 and summary['delivery_rate'] == 1.0
    export = tmp_path_factory.mktemp('out') / 'joined.jsonl'
    assert evallog_report.main([str(log_dir), '--export', str(export), '--json']) == 0
    assert len(export.read_text(encoding='utf-8').splitlines()) == 2
