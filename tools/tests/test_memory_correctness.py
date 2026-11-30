"""Relationship memory correctness (staging pass 2): preference supersession and pair-scoped forget.

Offline: a temporary RelationshipStore on a simulated clock. No database, no model.
"""

from pathlib import Path
import sys

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent))

import chatter_relationships as rel  # noqa: E402
from chatter_personality import generate_profile  # noqa: E402

BOT, BOT2, FRIEND, THIRD = 930001, 930005, 930002, 930004


class Clock:
    def __init__(self):
        self.t = 1_795_000_000.0

    def __call__(self):
        return self.t


def store(path, clock):
    return rel.RelationshipStore(path, clock=clock, cooldown=1, daily_cap=50, recall_chance=100)


_SEQ = [0]


def say(s, clock, observer, other, text, kind='preference', channel='party', audience=None):
    clock.t += 1000
    _SEQ[0] += 1
    s.observe([rel.Observation(observer, other, f'k{_SEQ[0]}', kind, f'Tamsin said: {text}', channel,
                               tuple(audience or (observer, other)))], {observer: generate_profile(observer)})


def notes(s, observer, other):
    with s.connection() as db:
        return [r['text'] for r in db.execute('SELECT text FROM relationship_memories WHERE observer=? AND other=? '
                                              'ORDER BY id', (observer, other))]


def test_correction_supersedes_the_older_preference_and_survives_restart(tmp_path):
    clock = Clock()
    s = store(tmp_path / 'rel.sqlite3', clock)
    say(s, clock, BOT, FRIEND, 'i prefer tanking')
    say(s, clock, BOT, FRIEND, 'actually i prefer healing now')
    assert notes(s, BOT, FRIEND) == ['Tamsin said: actually i prefer healing now']
    recalled = s.recall(BOT, FRIEND, [BOT, FRIEND], 'party', 'do you remember what i prefer?')
    assert [r['text'] for r in recalled] == ['Tamsin said: actually i prefer healing now']
    assert s.superseded == 1
    again = store(tmp_path / 'rel.sqlite3', clock)
    assert notes(again, BOT, FRIEND) == ['Tamsin said: actually i prefer healing now']


def test_unrelated_or_additive_preferences_are_kept():
    assert not rel.supersedes('A said: i like mining', 'A said: i like fishing')        # additive
    assert not rel.supersedes('A said: i prefer healing', 'A said: i prefer bows')      # other subject
    assert not rel.supersedes('A said: i prefer pvp and healing', 'A said: i prefer tanking')   # two subjects
    assert rel.supersedes('A said: i hate tanking', 'A said: i love tanking')           # same item flipped
    assert rel.supersedes("A said: i don't like bows anymore", 'A said: i prefer bows')


def test_additive_likes_both_stay(tmp_path):
    clock = Clock()
    s = store(tmp_path / 'rel.sqlite3', clock)
    say(s, clock, BOT, FRIEND, 'i like fishing')
    say(s, clock, BOT, FRIEND, 'i like mining')
    assert len(notes(s, BOT, FRIEND)) == 2


def test_supersession_stays_inside_the_pair_and_the_kind(tmp_path):
    clock = Clock()
    s = store(tmp_path / 'rel.sqlite3', clock)
    say(s, clock, BOT, THIRD, 'i prefer tanking')                 # same bot, another player
    say(s, clock, BOT2, FRIEND, 'i prefer tanking')               # another bot, same player
    say(s, clock, BOT, FRIEND, 'i will tank deadmines tonight', kind='plan')
    say(s, clock, BOT, FRIEND, 'i prefer tanking')
    say(s, clock, BOT, FRIEND, 'actually i prefer healing now')
    assert notes(s, BOT, THIRD) == ['Tamsin said: i prefer tanking']
    assert notes(s, BOT2, FRIEND) == ['Tamsin said: i prefer tanking']
    assert notes(s, BOT, FRIEND) == ['Tamsin said: i will tank deadmines tonight',
                                     'Tamsin said: actually i prefer healing now']


def test_private_note_is_retired_by_a_later_correction_without_leaking_it(tmp_path):
    clock = Clock()
    s = store(tmp_path / 'rel.sqlite3', clock)
    say(s, clock, BOT, FRIEND, 'i prefer tanking', channel='whisper')
    say(s, clock, BOT, FRIEND, 'i prefer healing now', channel='party', audience=(BOT, FRIEND, THIRD))
    assert notes(s, BOT, FRIEND) == ['Tamsin said: i prefer healing now']
    # The surviving note keeps its own audience rules: a party note is public to that party only.
    assert s.recall(BOT, FRIEND, [BOT, FRIEND, THIRD], 'party', 'what do i prefer?')
    assert not s.recall(BOT, FRIEND, [BOT, FRIEND, THIRD, BOT2], 'party', 'what do i prefer?')


def test_forget_clears_one_pair_only_and_persists(tmp_path):
    clock = Clock()
    s = store(tmp_path / 'rel.sqlite3', clock)
    say(s, clock, BOT, FRIEND, 'i prefer bows')
    say(s, clock, BOT, FRIEND, 'i will run gnomeregan tuesday', kind='plan')
    say(s, clock, BOT, THIRD, 'i prefer bows')
    say(s, clock, BOT2, FRIEND, 'i prefer bows')
    say(s, clock, FRIEND, BOT, 'i prefer bows')                   # the reverse direction is another pair
    assert s.relationship(BOT, FRIEND)['familiarity'] > 0
    assert s.forget(BOT, FRIEND) == 2
    assert notes(s, BOT, FRIEND) == []
    assert s.relationship(BOT, FRIEND) == rel.neutral()
    for pair in ((BOT, THIRD), (BOT2, FRIEND), (FRIEND, BOT)):
        assert notes(s, *pair) == ['Tamsin said: i prefer bows']
    again = store(tmp_path / 'rel.sqlite3', clock)
    assert notes(again, BOT, FRIEND) == [] and again.relationship(BOT, FRIEND) == rel.neutral()
    assert notes(again, BOT, THIRD) == ['Tamsin said: i prefer bows']
