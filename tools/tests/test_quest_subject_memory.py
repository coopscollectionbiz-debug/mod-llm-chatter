"""Capital quest reuse: one quest must not keep restarting idle General talk (offline)."""
from contextlib import ExitStack
from pathlib import Path
import sys
import threading
from unittest.mock import Mock, patch

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
import test_normal_mode_player_chat  # noqa: F401,E402 - optional SDK stubs
import chatter_subjects as subjects  # noqa: E402
from chatter_db import ZoneDataCache  # noqa: E402

SW = ('general', 1519)
Q1 = {'quest_id': 14069, 'quest_name': 'A Most Puzzling Circumstance', 'quest_level': 80}
POOL = [dict(Q1, quest_id=i, quest_name=f'Quest {i}') for i in range(100, 112)]


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class Rows:
    """Fake llm_chatter_messages: queue_id -> first-line outcome."""
    def __init__(self):
        self.rows = {}

    def cursor(self, dictionary=True):
        rows = self.rows
        cur = Mock()
        state = {}
        cur.execute.side_effect = lambda sql, args: state.update(row=rows.get(args[0]))
        cur.fetchone.side_effect = lambda: state.get('row')
        return cur


def memory(minutes=60):
    clock = Clock()
    return subjects.SubjectMemory(minutes * 60, clock=clock), clock


def deliver(mem, db, token, queue_id, drop=None):
    mem.track(token, queue_id)
    db.rows[queue_id] = {'delivered': 1, 'drop_reason': drop}
    mem.settle(db)


# -- the memory itself -----------------------------------------------------------

def test_one_quest_pool_opens_once_per_cooldown():
    mem, clock = memory()
    db = Rows()
    quest, token = mem.pick(SW, [Q1])
    assert quest is Q1
    assert mem.pick(SW, [Q1]) == (None, None)          # pending: a second opener cannot take it
    deliver(mem, db, token, 1)
    for minutes in (1, 30, 59.9):
        clock.t = 1_000_000.0 + minutes * 60
        assert mem.pick(SW, [Q1]) == (None, None)
    clock.t = 1_000_000.0 + 60 * 60 + 1
    assert mem.pick(SW, [Q1])[0] is Q1                 # cooldown expired


def test_cooldown_starts_at_confirmed_delivery_not_at_selection():
    mem, clock = memory()
    db = Rows()
    _, token = mem.pick(SW, [Q1])
    mem.track(token, 7)
    clock.t += 600                                      # line still waiting in the queue
    db.rows[7] = {'delivered': 0, 'drop_reason': None}
    mem.settle(db)
    assert mem.pick(SW, [Q1]) == (None, None)
    db.rows[7] = {'delivered': 1, 'drop_reason': None}
    mem.settle(db)                                      # delivered at t0 + 600
    clock.t += 3600 - 1
    assert mem.pick(SW, [Q1]) == (None, None)
    clock.t += 2
    assert mem.pick(SW, [Q1])[0] is Q1


def test_several_quests_rotate_without_repeats():
    mem, clock = memory()
    db = Rows()
    seen = []
    for qid in range(len(POOL)):
        quest, token = mem.pick(SW, POOL)
        assert quest is not None
        seen.append(quest['quest_id'])
        deliver(mem, db, token, 100 + qid)
        clock.t += 120
    assert len(set(seen)) == len(POOL)                 # every quest once before any repeats
    assert mem.pick(SW, POOL) == (None, None)          # all used within the hour: go plain


def test_audiences_are_separate():
    mem, _ = memory()
    db = Rows()
    _, token = mem.pick(SW, [Q1])
    deliver(mem, db, token, 1)
    assert mem.pick(('general', 1637), [Q1])[0] is Q1  # Orgrimmar's General never heard it
    assert mem.pick(SW, [Q1]) == (None, None)


def test_suppressed_first_attempt_releases_the_subject():
    mem, _ = memory()
    db = Rows()
    _, token = mem.pick(SW, [Q1])
    deliver(mem, db, token, 1, drop='general_ambient_audience_busy')
    quest, token2 = mem.pick(SW, [Q1])                 # never reached chat: free again at once
    assert quest is Q1 and token2 != token
    assert mem.stats['released_dropped'] == 1


@pytest.mark.parametrize('drop', ['expired', 'superseded', 'claim_stale'])
def test_any_drop_reason_releases(drop):
    mem, _ = memory()
    db = Rows()
    _, token = mem.pick(SW, [Q1])
    deliver(mem, db, token, 1, drop=drop)
    assert mem.pick(SW, [Q1])[0] is Q1


def test_unqueued_and_lost_reservations_are_released():
    mem, clock = memory()
    db = Rows()
    _, token = mem.pick(SW, [Q1])
    mem.release(token)                                  # provider failure / guard rejection
    _, token = mem.pick(SW, [Q1])
    mem.track(token, 9)                                 # queued id never appears
    clock.t += subjects.PENDING_SECONDS - 1
    mem.settle(db)
    assert mem.pick(SW, [Q1]) == (None, None)
    clock.t += 2
    mem.settle(db)
    assert mem.pick(SW, [Q1])[0] is Q1
    _, token = mem.pick(SW, [Q1])                       # reserved, never tracked (crash mid-way)
    clock.t += subjects.PENDING_SECONDS + 1
    assert mem.pick(SW, [Q1])[0] is Q1


def test_concurrent_openers_cannot_both_take_the_only_quest():
    mem, _ = memory()
    barrier = threading.Barrier(8)
    got = []

    def worker():
        barrier.wait()
        got.append(mem.pick(SW, [Q1])[0])
    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(1 for q in got if q is not None) == 1


def test_state_is_bounded():
    clock = Clock()
    mem = subjects.SubjectMemory(3600, clock=clock, max_subjects=16)
    db = Rows()
    for zone in range(200):
        quest, token = mem.pick(('general', zone), [Q1])
        deliver(mem, db, token, zone + 1)
    assert len(mem.cooling) + len(mem.reserved) <= 16
    for zone in range(200):
        mem.pick(('general', 10_000 + zone), [Q1])     # never tracked
    assert len(mem.reserved) <= 16
    clock.t += 3601
    mem.pick(SW, [Q1])
    assert len(mem.cooling) == 0                        # lifetime: entries expire with the cooldown


def test_zero_cooldown_keeps_the_old_behaviour():
    mem, _ = memory(minutes=0)
    assert mem.pick(SW, [Q1]) == (Q1, None)
    assert mem.pick(SW, [Q1]) == (Q1, None)


def test_configure_reads_the_documented_key():
    subjects.configure({'LLMChatter.General.QuestSubjectCooldownMinutes': '15'})
    assert subjects.memory().cooldown == 900
    subjects.configure({})
    assert subjects.memory().cooldown == 3600
    conf = (TOOLS.parent / 'conf' / 'mod_llm_chatter.conf.dist').read_text(encoding='utf-8')
    assert 'LLMChatter.General.QuestSubjectCooldownMinutes = 60' in conf


# -- the quest pool cache --------------------------------------------------------

def test_quest_cache_is_keyed_by_level_band():
    cache = ZoneDataCache()
    cache.set_quests(1519, [Q1], 80)
    cache.set_quests(1519, POOL, 20)
    assert cache.get_quests(1519, 80) == [Q1]
    assert cache.get_quests(1519, 20) == POOL
    assert cache.get_quests(1519, 50) is None


def test_query_zone_quests_caches_per_level(monkeypatch):
    import chatter_db
    monkeypatch.setattr(chatter_db, 'zone_cache', ZoneDataCache())
    calls = []

    def fake_conn(config, database=None):
        conn = Mock()
        cur = Mock()
        cur.execute.side_effect = lambda sql, args: calls.append(args)
        cur.fetchall.side_effect = lambda: [Q1] if calls[-1][1] >= 70 else POOL
        conn.cursor.return_value = cur
        return conn
    monkeypatch.setattr(chatter_db, 'get_db_connection', fake_conn)
    assert chatter_db.query_zone_quests({}, 1519, 80) == [Q1]
    assert chatter_db.query_zone_quests({}, 1519, 20) == POOL      # not the level-80 pool
    assert chatter_db.query_zone_quests({}, 1519, 80) == [Q1]
    assert len(calls) == 2


# -- through the ambient processors ----------------------------------------------

BOT_A = {'guid': 1, 'name': 'Chippyjr', 'race': 'Human', 'class': 'Warrior', 'level': 80, 'zone': 'Elwynn'}
BOT_B = {'guid': 2, 'name': 'Saelzie', 'race': 'Night Elf', 'class': 'Druid', 'level': 80, 'zone': 'Elwynn'}


@pytest.fixture
def ambient(monkeypatch):
    import chatter_ambient
    clock = Clock()
    monkeypatch.setattr(subjects, '_memory', subjects.SubjectMemory(3600, clock=clock))
    return chatter_ambient, clock


def run(ambient_mod, kind, bots, quests, response, request_id):
    with ExitStack() as stack:
        p = lambda name, **kw: stack.enter_context(patch.object(ambient_mod, name, **kw))  # noqa: E731
        p('willing_to_speak', return_value=True)
        p('_general_busy', return_value=False)
        p('query_zone_quests', return_value=quests)
        p('select_topic', return_value=None)
        p('_build_zone_metadata', return_value={})
        p('get_recent_zone_messages', return_value=[])
        p('maybe_queue_group_general_reaction')
        p('_zone_delivery_delay', return_value=2.0)
        p('_reserve_zone_delivery_window', return_value=2.0)
        p('calculate_dynamic_delay', return_value=3.0)
        p('call_llm', return_value=response)
        quest_stmt = p('build_quest_statement_prompt', return_value='QUEST')
        quest_conv = p('build_quest_conversation_prompt', return_value='QUEST')
        plain_stmt = p('build_plain_statement_prompt', return_value='PLAIN')
        plain_conv = p('build_plain_conversation_prompt', return_value='PLAIN')
        inserted = p('insert_chat_message')
        config = {'LLMChatter.TalentInjectionChance': 0, 'LLMChatter.ChatterMode': 'normal'}
        request = {'id': request_id, 'message_type': 'quest', 'zone_id': 12}
        if kind == 'statement':
            ambient_mod.process_statement(Mock(), Mock(), Mock(), config, request, dict(bots[0]))
            used_quest = quest_stmt.called
            used_plain = plain_stmt.called
        else:
            ambient_mod.process_conversation(Mock(), Mock(), Mock(), config, request, [dict(b) for b in bots])
            used_quest = quest_conv.called
            used_plain = plain_conv.called
        return used_quest, used_plain, inserted.call_count


STMT = '{"message": "anyone else stuck on that one?"}'
CONV = '[{"speaker": "Chippyjr", "message": "that quest again"}, {"speaker": "Saelzie", "message": "yep"}]'


def test_different_speakers_and_paths_share_one_memory(ambient):
    mod, clock = ambient
    db = Rows()
    assert run(mod, 'statement', [BOT_A], [Q1], STMT, 1)[:2] == (True, False)
    subjects._memory.settle(db)                          # not delivered yet: still pending
    assert run(mod, 'statement', [BOT_B], [Q1], STMT, 2)[:2] == (False, True)
    db.rows[1] = {'delivered': 1, 'drop_reason': None}
    subjects._memory.settle(db)
    clock.t += 1800
    assert run(mod, 'conversation', [BOT_B, BOT_A], [Q1], CONV, 3)[:2] == (False, True)
    clock.t += 1801
    assert run(mod, 'conversation', [BOT_B, BOT_A], [Q1], CONV, 4)[:2] == (True, False)


def test_provider_failure_gives_the_quest_back(ambient):
    mod, _ = ambient
    assert run(mod, 'statement', [BOT_A], [Q1], None, 1) == (True, False, 0)
    assert run(mod, 'conversation', [BOT_A, BOT_B], [Q1], None, 2)[0] is True
    assert run(mod, 'statement', [BOT_A], [Q1], STMT, 3)[0] is True


def test_quest_id_is_logged_for_subject_level_measurement():
    source = (TOOLS / 'chatter_ambient.py').read_text(encoding='utf-8')
    assert source.count("chosen_topic = f\"quest:{quest_data.get('quest_id')}\"") == 3


def test_player_questions_about_a_quest_are_never_gated():
    for name in ('chatter_general.py', 'chatter_reply.py', 'chatter_knowledge.py', 'chatter_whisper.py',
                 'chatter_group_handlers.py', 'chatter_followup.py'):
        assert 'chatter_subjects' not in (TOOLS / name).read_text(encoding='utf-8'), name
