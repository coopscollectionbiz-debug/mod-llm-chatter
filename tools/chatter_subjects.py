"""Shared subject memory for ambient quest openers in General.

One quest should not keep restarting idle General talk. In a capital the
level-band pool can hold a single eligible quest, and every ambient opener
used to pick it with ``random.choice``: switching speaker or phrasing did not
help, because nothing remembered what the channel had just been told.

Lifecycle of one subject ``(audience, quest_id)``; the audience is the General
channel of one zone (``('general', zone_id)``):

- ``pick`` chooses among quests that are neither pending nor cooling down and
  reserves the choice (under a lock, so two workers cannot pick it at once);
- ``track`` links the reservation to the queued line (``queue_id``);
- ``settle`` (the bridge's periodic cleanup) reads the existing delivery
  outcome of the first line: delivered with no drop reason starts the
  cooldown at that moment; dropped (busy hold, expiry, suppression) releases
  the reservation; a line that never appears is released after
  ``PENDING_SECONDS``;
- ``release`` gives the subject back when nothing was queued (provider
  failure, guard rejection, too similar to recent chat).

Only ambient quest openers use this. Player questions and follow-ups about a
quest go through the reply and knowledge paths and are never gated, and a
conversation that was already queued finishes under the existing General
holds. State is in memory, bounded in size and lifetime, and costs no provider
call and no world-thread query (one indexed read per pending line during the
bridge's own cleanup).
"""
import logging
import random
import threading
import time
from collections import Counter

LOG = logging.getLogger(__name__)

DEFAULT_COOLDOWN_MINUTES = 60
PENDING_SECONDS = 900      # a reserved line not seen in the queue by then is released
MAX_SUBJECTS = 1024        # cooling + pending entries kept, oldest dropped first


def audience_for(channel, zone_id):
    return (str(channel or 'general'), int(zone_id or 0))


class SubjectMemory:
    def __init__(self, cooldown_seconds=DEFAULT_COOLDOWN_MINUTES * 60, *, clock=time.time,
                 pending_seconds=PENDING_SECONDS, max_subjects=MAX_SUBJECTS):
        self.cooldown = max(0, int(cooldown_seconds))
        self.clock = clock
        self.pending_seconds = pending_seconds
        self.max_subjects = max_subjects
        self.lock = threading.Lock()
        self.cooling = {}     # (audience, quest_id) -> delivered_at
        self.reserved = {}    # token -> (key, reserved_at, queue_id or None)
        self._next = 0
        self.stats = Counter()

    # -- selection ---------------------------------------------------------
    def _busy(self, key, now):
        if any(item[0] == key for item in self.reserved.values()):
            return True
        delivered = self.cooling.get(key)
        return delivered is not None and now - delivered < self.cooldown

    def pick(self, audience, quests, rng=random):
        """Return ``(quest, token)`` for a quest free in this audience, or ``(None, None)``."""
        if not quests:
            return None, None
        if not self.cooldown:
            return rng.choice(quests), None
        now = self.clock()
        with self.lock:
            self._prune(now)
            free = [q for q in quests if not self._busy((audience, _qid(q)), now)]
            if not free:
                self.stats['all_cooling'] += 1
                return None, None
            quest = rng.choice(free)
            while len(self.reserved) >= self.max_subjects:
                self.reserved.pop(next(iter(self.reserved)))
            self._next += 1
            token = self._next
            self.reserved[token] = ((audience, _qid(quest)), now, None)
            self.stats['reserved'] += 1
            return quest, token

    def track(self, token, queue_id):
        if token is None or queue_id is None:
            return
        with self.lock:
            item = self.reserved.get(token)
            if item is not None:
                self.reserved[token] = (item[0], item[1], int(queue_id))

    def release(self, token):
        """Nothing was queued for this reservation."""
        if token is None:
            return
        with self.lock:
            if self.reserved.pop(token, None) is not None:
                self.stats['released_unqueued'] += 1

    def confirm(self, token, delivered_at=None):
        with self.lock:
            item = self.reserved.pop(token, None)
            if item is None:
                return
            self.cooling[item[0]] = self.clock() if delivered_at is None else delivered_at
            self.stats['delivered'] += 1
            self._bound()

    # -- delivery outcomes -------------------------------------------------
    def settle(self, db):
        """Read the first line's delivery outcome for every tracked reservation."""
        with self.lock:
            waiting = [(t, item) for t, item in self.reserved.items()]
        if not waiting:
            return
        now = self.clock()
        cursor = db.cursor(dictionary=True)
        try:
            for token, (key, reserved_at, queue_id) in waiting:
                row = None
                if queue_id is not None:
                    cursor.execute('SELECT delivered, drop_reason FROM llm_chatter_messages WHERE queue_id = %s '
                                   'ORDER BY sequence LIMIT 1', (queue_id,))
                    row = cursor.fetchone()
                if row is None:
                    if now - reserved_at > self.pending_seconds:
                        with self.lock:
                            if self.reserved.pop(token, None) is not None:
                                self.stats['expired'] += 1
                    continue
                if not int(row['delivered'] or 0):
                    continue
                if row.get('drop_reason'):
                    with self.lock:
                        if self.reserved.pop(token, None) is not None:
                            self.stats['released_dropped'] += 1
                    continue
                self.confirm(token, now)
        finally:
            cursor.close()

    # -- bounds ------------------------------------------------------------
    def _prune(self, now):
        if self.cooling:
            self.cooling = {k: t for k, t in self.cooling.items() if now - t < self.cooldown}
        for token, (_, reserved_at, queue_id) in list(self.reserved.items()):
            if queue_id is None and now - reserved_at > self.pending_seconds:
                del self.reserved[token]
                self.stats['expired'] += 1

    def _bound(self):
        while len(self.cooling) + len(self.reserved) > self.max_subjects and self.cooling:
            self.cooling.pop(min(self.cooling, key=self.cooling.get))


def _qid(quest):
    return int(quest.get('quest_id') or 0)


_memory = SubjectMemory()


def configure(config):
    global _memory
    try:
        minutes = int(config.get('LLMChatter.General.QuestSubjectCooldownMinutes', DEFAULT_COOLDOWN_MINUTES))
    except (TypeError, ValueError):
        minutes = DEFAULT_COOLDOWN_MINUTES
    _memory = SubjectMemory(max(0, min(1440, minutes)) * 60)


def memory():
    return _memory


def pick_quest(channel, zone_id, quests):
    return _memory.pick(audience_for(channel, zone_id), quests)


def track(token, queue_id):
    _memory.track(token, queue_id)


def release(token):
    _memory.release(token)


def settle_pending(db):
    try:
        _memory.settle(db)
    except Exception:
        LOG.warning('Quest subject settle failed; reservations stay pending', exc_info=True)
