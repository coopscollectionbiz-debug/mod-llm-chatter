"""Overnight audit (2026-11-28/29) fixes: each test reproduces the finding it fixes."""

from collections import Counter
from pathlib import Path
import sys

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent))
sys.path.insert(0, str(TESTS / 'integration'))

SRC = TESTS.parents[1] / 'src'


def test_ordinary_dungeon_run_does_not_read_ecstatic():
    import chatter_group_state as gs
    gs._bot_mood_scores.clear()
    run = ['kill'] * 6 + ['loot'] + ['kill'] * 5 + ['boss_kill', 'epic_loot'] + ['kill'] * 6 \
        + ['death', 'resurrect'] + ['kill'] * 4 + ['boss_kill', 'loot', 'quest']
    labels = Counter()
    for event in run:
        gs.update_bot_mood(9001, 77, event)
        labels[gs.get_bot_mood_label(9001, 77)] += 1
    assert labels['ecstatic'] == 0              # was 22/29 at kill = loot = +1.0
    assert labels['cheerful'] > 0                # bosses still lift the mood
    gs._bot_mood_scores.clear()
    for event in ['kill'] * 4 + ['wipe', 'death', 'kill', 'kill', 'wipe']:
        gs.update_bot_mood(9002, 77, event)
    assert gs.get_bot_mood_label(9002, 77) in ('gloomy', 'miserable')


class Cursor:
    def __init__(self, deletions):
        self.deletions, self.sql, self.rowcount = deletions, [], 0

    def execute(self, sql, params=()):
        self.sql.append(sql)
        if sql.startswith('DELETE'):
            kind = 'used' if 'used = 1' in sql else 'oldest'
            self.rowcount = 1 if kind in self.deletions else 0
        elif 'COUNT' in sql:
            self.rowcount = 0

    def fetchone(self):
        return (30,)

    def close(self):
        pass


class Conn:
    def __init__(self, cursor):
        self.c = cursor

    def cursor(self, *a, **k):
        return self.c

    def commit(self):
        pass


def test_full_memory_pool_rotates_instead_of_freezing():
    import chatter_memory as cm
    cursor = Cursor({'oldest'})                  # nothing is ever marked used
    assert cm._ensure_cap_and_insert(Conn(cursor), 1, 2, 3, 'boss_kill', 'x', 'neutral', None, 0.0, 1, 30)
    deletes = [s for s in cursor.sql if s.startswith('DELETE')]
    assert any('used = 1' in s for s in deletes)
    assert any("memory_type <> 'first_meeting'" in s and 'ORDER BY created_at ASC' in s for s in deletes)
    assert any(s.startswith('INSERT') for s in cursor.sql)


def test_guild_turn_cancellation_is_a_visible_drop():
    guild = (SRC / 'LLMChatterGuild.cpp').read_text(encoding='utf-8')
    body = guild[guild.index('void CancelSupersededGuildReplies('):guild.index('void CancelGuildRepliesSupersededByHuman(')]
    assert "m.drop_reason = 'guild_superseded_turn'" in body
    import rollout_report
    assert rollout_report.INTENTIONAL['guild_superseded_turn'] == 'newer_human_activity'


def test_whisper_replies_use_their_own_expiry_at_delivery():
    import importlib
    policy = (SRC / 'LLMChatterDeliveryPolicy.h').read_text(encoding='utf-8')
    assert "('player_general_msg','bot_group_player_msg','bot_player_whisper')" in policy
    bridge = (TESTS.parent / 'llm_chatter_bridge.py').read_text(encoding='utf-8')
    assert "drop_reason = COALESCE(drop_reason, 'stale_sweep_expired')" in bridge
    rollout_report = importlib.import_module('rollout_report')
    assert rollout_report.classify_drop('stale_sweep_expired')[0] == 'expired'


def test_factual_heldout_misses_are_fixed():
    from chatter_factual import check
    assert check('it flies to sentinel hill and lakeshire mostly', '',
                 'where does the gryphon from stormwind go?') == 'unsupported_travel'
    identity = ('DATA:\n{"kind":"npc_service","source":"server_data","status":"verified","service":"trainer",'
                '"specialty":"first aid","trainers":[{"name":"Shaina Fuller","title":"First Aid Trainer"}]}')
    assert check('Arnok teaches it', identity, 'who teaches first aid?') == 'contradicts_evidence'
    assert check('She teaches it', identity, 'who teaches first aid?') == ''
    assert check('Shaina Fuller teaches it', identity, 'who teaches first aid?') == ''
    assert check('no clue tbh, your map should show where the flight master is', '',
                 'which way to redridge?') == ''


def test_asking_about_a_preference_recalls_it(tmp_path):
    import chatter_relationships as rel
    from chatter_personality import generate_profile
    clock = [1_795_000_000.0]
    s = rel.RelationshipStore(tmp_path / 'rel.sqlite3', clock=lambda: clock[0], cooldown=1, recall_chance=100)
    s.observe([rel.Observation(1, 2, 'k1', 'preference', 'i prefer bows', 'party', (1, 2))], {1: generate_profile(1)})
    clock[0] += 60
    assert [r['text'] for r in s.recall(1, 2, [1, 2], 'party', 'do you remember what i prefer?')] == ['i prefer bows']
    assert s.recall(1, 2, [1, 2], 'party', 'nice weather today') == []          # still needs relevance
    assert s.recall(1, 2, [1, 2, 3], 'party', 'what do i prefer') == []           # scope unchanged


def test_join_greeting_does_not_ask_the_plan_twice():
    import chatter_group_prompts as gp
    bot = {'guid': 7, 'name': 'Merrow', 'race': 'Human', 'class': 'Warrior', 'level': 20, 'gender': 'male'}
    prompt = str(gp.build_bot_greeting_prompt(bot, ['quiet', 'reserved', 'laid-back'], 'normal',
                                              chat_history='Ilsa: hey, what are we running?',
                                              members=['Tamsin', 'Ilsa', 'Merrow'], player_name='Tamsin',
                                              group_size=3))
    assert 'already asked about the plan' in prompt


def test_forced_participation_text_is_rewritten():
    from chatter_personality import flexible_conversation
    text = flexible_conversation('IMPORTANT: EVERY speaker MUST have at least one message - do NOT skip any '
                                 'participant. Let it flow.')
    assert 'EVERY speaker MUST' not in text and 'may stay silent' in text


def test_personality_labels_name_distinct_traits():
    from collections import Counter
    from chatter_mode import resolve_player_personality
    labels = Counter(', '.join(resolve_player_personality(f'B{g}', mode='normal', guid=g)[0])
                     for g in range(1, 401))
    assert len(labels) >= 60                         # was ~3 dominant labels
    assert labels.most_common(1)[0][1] < 400 * 0.2
    for g in range(1, 401):
        assert len(resolve_player_personality(f'B{g}', mode='normal', guid=g)[0]) == 3
