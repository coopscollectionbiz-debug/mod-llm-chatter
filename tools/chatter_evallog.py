"""Evaluation log: every model generation with its context and fate.

For offline deep-dive evaluation. Unlike the request log
(``llm_requests.jsonl``: prompt and response only), each generation here is
linked to what happened next:

- ``session``  one per bridge start: code version and the settings that shape
               output (provider, model, temperature, pipeline, mode, ...).
- ``gen``      one per model call: surface, event, the exact system/user
               prompt sent, the raw response, latency, guard verdict.
- ``verdict``  a later decision about a generation (reactive claim checks,
               fallback substitution).
- ``line``     one per chat line the bridge tried to queue: text before and
               after unslop, unslop fixes, why it was not queued, message id.
- ``outcome``  delivery result read back from ``llm_chatter_messages``
               before the row is pruned: delivered, or ``drop_reason``; with
               event-to-delivery and deadline margin computed by the database
               on its own clock (schema 2).
- ``event``    one per claimed event: how the bridge finished it (handled,
               declined, lifecycle-suppressed, failed). Content-free. (schema 2)
- ``decision`` a content-free social decision (silent/respond + reason) from
               ``chatter_trace``, inside an event scope. (schema 2)
- ``cache``    a precache row inserted by the bridge (row id, category) and
               ``cache_outcome`` its later status: used (with age at use),
               expired, or removed before the bridge could read it. (schema 2)

Records join on ``gen_id`` and ``message_id``; ``tools/evallog_report.py``
does the join and summary.

Config ([BRIDGE]):
  LLMChatter.EvalLog.Enable          0
  LLMChatter.EvalLog.Dir             '' -> <RequestLog dir>/eval
  LLMChatter.EvalLog.RetentionDays   30
  LLMChatter.EvalLog.MaxTotalMB      1024
  LLMChatter.EvalLog.SamplePercent   100
  LLMChatter.EvalLog.RedactWhispers  1   content of private whispers is replaced
  LLMChatter.EvalLog.Compress        1   finished days are gzipped

The log holds player chat and character names. It is written only to local
disk, never sent anywhere, and API keys are never part of a record.

Writes go through a bounded queue to one background thread, so the call path
never waits on disk. If the queue is full the record is dropped and counted.
Never raises into callers.
"""

from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import gzip
import json
import logging
from pathlib import Path
import queue
import random
import shutil
import subprocess
import threading
import time
import uuid

logger = logging.getLogger(__name__)

SCHEMA = 2
_PREFIX = 'chatter-eval-'
_REDACTED = '[redacted whisper]'
_LOOSE_LINK_SECONDS = 120   # a line with no event scope links to a gen this recent
_TRACK_LIMIT = 50000        # message ids awaiting a delivery outcome
_OUTCOME_GIVE_UP = 2 * 3600  # rows are pruned an hour after delivery
_SESSION_KEYS = (
    'LLMChatter.Provider', 'LLMChatter.Model', 'LLMChatter.Temperature', 'LLMChatter.MaxTokens',
    'LLMChatter.ChatterMode', 'LLMChatter.Dialogue.Pipeline', 'LLMChatter.Dialogue.MaxTokens',
    'LLMChatter.Surfaces.Enable', 'LLMChatter.Unslop.Enable', 'LLMChatter.Unslop.RejectSoftTells',
    'LLMChatter.Knowledge.Enable', 'LLMChatter.Context.LiveStateEnable', 'LLMChatter.Whisper.Enable',
    'LLMChatter.Actions.Enable', 'LLMChatter.PlayerChat.ConversationalWho', 'LLMChatter.Dialogue.FallbackEnable',
)

_enabled = False
_sample = 1.0
_redact_whispers = True
_session_id = ''
_writer = None
_state = {'requested': False, 'state': 'disabled', 'error': '', 'directory': ''}
_stats = {'written': 0, 'dropped': 0, 'errors': 0, 'unsampled': 0}
_tracked = OrderedDict()   # message_id -> (gen_id, queued_monotonic)
_cache_tracked = OrderedDict()   # cache row id -> (gen_id, inserted_monotonic, category)
_tracked_lock = threading.Lock()
_local = threading.local()


# -- configuration -------------------------------------------------------------

def _unquote(value):
    """Strip one pair of matching outer quotes ("..." or '...'); the path inside is kept as is."""
    value = str(value or '').strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
        return value[1:-1]
    return value


def config_dir(config):
    """The evaluation-log directory the bridge will use (same rule the healthcheck checks)."""
    directory = _unquote(config.get('LLMChatter.EvalLog.Dir', ''))
    if not directory:
        request_log = _unquote(config.get('LLMChatter.RequestLog.Path', '/logs/llm_requests.jsonl'))
        directory = str(Path(request_log).parent / 'eval')
    return directory


def configure(config):
    """Read settings once at bridge start. Safe to call again (tests).

    Deliberately disabled (Enable = 0): quiet, ``status()['state'] == 'disabled'``.
    Enabled but initialisation fails: an ERROR naming the directory and the
    error, and ``status()['state'] == 'failed'`` so the healthcheck and the
    canary preflight can fail on it. Chat keeps working either way.
    """
    global _enabled, _sample, _redact_whispers, _session_id, _writer, _state
    shutdown()
    _enabled = str(config.get('LLMChatter.EvalLog.Enable', '0')).strip() == '1'
    _state.update({'requested': _enabled, 'state': 'disabled', 'error': '', 'directory': ''})
    if not _enabled:
        return
    directory = ''
    try:
        _sample = min(100.0, max(0.0, float(config.get('LLMChatter.EvalLog.SamplePercent', 100)))) / 100.0
        _redact_whispers = str(config.get('LLMChatter.EvalLog.RedactWhispers', '1')).strip() == '1'
        directory = config_dir(config)
        _state['directory'] = directory
        _writer = _Writer(Path(directory),
                          retention_days=int(config.get('LLMChatter.EvalLog.RetentionDays', 30)),
                          max_total_mb=int(config.get('LLMChatter.EvalLog.MaxTotalMB', 1024)),
                          compress=str(config.get('LLMChatter.EvalLog.Compress', '1')).strip() == '1')
        _writer.start()
    except Exception as exc:
        _state.update({'state': 'failed', 'error': f'{type(exc).__name__}: {exc}'})
        logger.error('EvalLog: ENABLED BUT NOT WRITING. Initialisation failed for directory %r (%s). '
                     'No evaluation records will be written; rollout metrics will be unavailable. '
                     'Fix LLMChatter.EvalLog.Dir and restart the bridge.', directory, _state['error'],
                     exc_info=True)
        _enabled = False
        _writer = None
        return
    _state['state'] = 'active'
    _session_id = uuid.uuid4().hex[:12]
    _put({'type': 'session', 'session': _session_id, 'code_version': _code_version(),
          'settings': {k.replace('LLMChatter.', ''): str(config[k]) for k in _SESSION_KEYS if k in config},
          'sample_percent': _sample * 100, 'redact_whispers': _redact_whispers})
    logger.info('EvalLog enabled -> %s (sample %d%%)', _writer.directory, int(_sample * 100))


def enabled():
    return _enabled


def status():
    """requested (Enable = 1), state ('disabled' | 'active' | 'failed'), error, directory."""
    return dict(_state)


_last_reminder = [0.0]


def remind_if_failed(now=None, every=600.0):
    """Repeat the failure every ``every`` seconds so it does not scroll away. Returns True if logged."""
    now = time.monotonic() if now is None else now
    if _state['state'] != 'failed' or now - _last_reminder[0] < every:
        return False
    _last_reminder[0] = now
    logger.error('EvalLog: still NOT WRITING (enabled, initialisation failed for %r: %s).',
                 _state['directory'], _state['error'])
    return True


def stats():
    out = dict(_stats)
    out['state'] = _state['state']
    out['queue'] = _writer.backlog() if _writer else 0
    with _tracked_lock:
        out['awaiting_outcome'] = len(_tracked)
        out['awaiting_cache_outcome'] = len(_cache_tracked)
    return out


def shutdown(timeout=5.0):
    """Flush and stop the writer (bridge exit, tests)."""
    global _writer, _enabled
    writer, _writer = _writer, None
    _enabled = False
    if writer is not None:
        writer.stop(timeout)
    with _tracked_lock:
        _tracked.clear()
        _cache_tracked.clear()


def flush(timeout=5.0):
    if _writer is not None:
        _writer.drain(timeout)


def _code_version():
    try:
        out = subprocess.run(['git', 'rev-parse', '--short', 'HEAD'], cwd=Path(__file__).parent,
                             capture_output=True, text=True, timeout=2)
        return out.stdout.strip() if out.returncode == 0 else ''
    except Exception:
        return ''


# -- linking lines to the generation that produced them -------------------------

class _Scope:
    __slots__ = ('event_id', 'event_type', 'gen_id', 'sampled', 'whisper')

    def __init__(self, event_id=None, event_type=''):
        self.event_id = event_id
        self.event_type = event_type or ''
        self.gen_id = None
        self.sampled = True
        self.whisper = 'whisper' in self.event_type


@contextmanager
def scope(event_id=None, event_type=''):
    """One event (or one ambient/idle build): lines link to its latest generation."""
    previous = getattr(_local, 'scope', None)
    _local.scope = _Scope(event_id, event_type)
    _local.loose = None
    try:
        yield _local.scope
    finally:
        _local.scope = previous


def current_gen():
    """gen_id of the generation the current code path is working from, or None."""
    current = getattr(_local, 'scope', None)
    if current is not None:
        return current.gen_id if current.sampled else None
    loose = getattr(_local, 'loose', None)
    if loose and time.monotonic() - loose[1] < _LOOSE_LINK_SECONDS:
        return loose[0]
    return None


def _is_whisper(*hints):
    return any('whisper' in str(h or '') for h in hints)


def is_private(label=''):
    """True when the model call being made belongs to a private whisper.

    Works whether or not the eval log is enabled: it reads the label, the
    dispatched event and the open event scope. The request log uses it too.
    """
    current = getattr(_local, 'scope', None)
    return bool((current is not None and current.whisper)
                or _is_whisper(label, _dispatch_info(label).get('event_type')))


def _content(text, whisper):
    if text is None:
        return None
    return _REDACTED if (whisper and _redact_whispers) else str(text)


# -- records -----------------------------------------------------------------------

def record_generation(*, label, provider, model, temperature, max_tokens, duration_ms, system_prompt,
                      user_prompt, response, failed, guard='', metadata=None):
    """Called once per model call (from ``call_llm``). Returns the gen_id or None."""
    if not _enabled:
        return None
    try:
        current = getattr(_local, 'scope', None)
        if random.random() >= _sample:
            _stats['unsampled'] += 1
            if current is not None:
                current.sampled, current.gen_id = False, None
            else:
                _local.loose = None
            return None
        dispatch = _dispatch_info(label)
        event_type = dispatch.get('event_type') or (current.event_type if current else '')
        whisper = _is_whisper(label, event_type)
        gen_id = uuid.uuid4().hex[:16]
        extra = dispatch.get('extra') or {}
        player_message = extra.get('player_message') or None
        _put({
            'type': 'gen', 'gen_id': gen_id, 'session': _session_id,
            'event_id': current.event_id if current else None, 'event_type': event_type,
            'label': label, 'surface': dispatch.get('surface', ''), 'scope': dispatch.get('scope', ''),
            'provider': provider, 'model': model, 'temperature': temperature, 'max_tokens': max_tokens,
            'duration_ms': duration_ms, 'failed': bool(failed), 'guard': guard or '',
            'context': {k: v for k, v in extra.items() if k != 'player_message' and _plain(v)},
            'player_message': _content(player_message, whisper),
            'metadata': {k: v for k, v in (metadata or {}).items() if _plain(v) and v != ''},
            'system_prompt': _content(system_prompt, whisper),
            'user_prompt': _content(user_prompt, whisper),
            'response': _content(response, whisper),
            'redacted': bool(whisper and _redact_whispers),
        })
        if current is not None:
            current.gen_id, current.sampled = gen_id, True
            current.whisper = current.whisper or whisper
        else:
            _local.loose = (gen_id, time.monotonic())
        return gen_id
    except Exception:
        _stats['errors'] += 1
        logger.debug('EvalLog: generation record failed', exc_info=True)
        return None


def record_verdict(gen_id=None, **fields):
    """A decision made after the model call (claim check, fallback)."""
    if not _enabled:
        return
    gen_id = gen_id or current_gen()
    if not gen_id:
        return
    _put({'type': 'verdict', 'gen_id': gen_id,
          **{k: v for k, v in fields.items() if _plain(v) and v not in ('', None)}})


def record_line(*, raw, final, fixes=(), status, message_id=None, channel='', bot_guid=None,
                bot_name='', sequence=0, event_id=None):
    """A chat line the bridge tried to queue. ``status`` is 'queued' or why not."""
    if not _enabled:
        return
    try:
        current = getattr(_local, 'scope', None)
        if current is not None and not current.sampled:
            return
        gen_id = current_gen()
        whisper = channel == 'whisper' or bool(current and current.whisper)
        _put({'type': 'line', 'gen_id': gen_id, 'session': _session_id,
              'event_id': event_id if event_id is not None else (current.event_id if current else None),
              'message_id': message_id, 'channel': channel, 'bot_guid': bot_guid, 'bot_name': bot_name,
              'sequence': sequence, 'status': status, 'fixes': list(fixes or ()),
              'raw': _content(raw, whisper), 'final': _content(final, whisper),
              'redacted': bool(whisper and _redact_whispers)})
        if message_id and status == 'queued':
            with _tracked_lock:
                _tracked[int(message_id)] = (gen_id, time.monotonic())
                while len(_tracked) > _TRACK_LIMIT:
                    _tracked.popitem(last=False)
    except Exception:
        _stats['errors'] += 1
        logger.debug('EvalLog: line record failed', exc_info=True)


_EVENT_STATUSES = {'handled', 'declined', 'suppressed', 'failed', 'unknown_type'}
_DECISION_KEYS = ('surface', 'decision', 'reason', 'outcome', 'addressed', 'fallback', 'model_ms', 'total_ms',
                  'deadline_ms')


def record_event(*, event_id, event_type, status, reason='', surface=''):
    """How the bridge finished one claimed event. Content-free; never sampled out.

    Without it a turn the social layer kept quiet left no trace at all, so
    suppression was invisible. One small record per event, written through
    the same background queue.
    """
    if not _enabled or status not in _EVENT_STATUSES:
        return
    try:
        if not surface:
            import chatter_surfaces
            surface = chatter_surfaces.surface_for('', event_type).name
    except Exception:
        surface = ''
    _put({'type': 'event', 'session': _session_id, 'event_id': event_id, 'event_type': event_type or '',
          'surface': surface, 'status': status, 'reason': str(reason or '')[:64]})


def record_decision(fields):
    """A chatter_trace decision inside an event scope (content-free keys only)."""
    if not _enabled:
        return
    current = getattr(_local, 'scope', None)
    if current is None:
        return
    record = {k: fields[k] for k in _DECISION_KEYS if k in fields and _plain(fields[k])}
    if not record:
        return
    _put({'type': 'decision', 'session': _session_id, 'event_id': fields.get('event_id', current.event_id),
          'event_type': current.event_type, 'gen_id': current.gen_id if current.sampled else None, **record})


def record_cache(*, cache_id, category, bot_guid=None, ttl_seconds=None):
    """A precache row the bridge inserted; links it to the generation that wrote it."""
    if not _enabled or not cache_id:
        return
    try:
        gen_id = current_gen()
        _put({'type': 'cache', 'session': _session_id, 'cache_id': int(cache_id), 'gen_id': gen_id,
              'category': str(category or '')[:48], 'ttl_s': ttl_seconds})
        with _tracked_lock:
            _cache_tracked[int(cache_id)] = (gen_id, time.monotonic(), str(category or '')[:48],
                                             int(ttl_seconds) if ttl_seconds else None)
            while len(_cache_tracked) > _TRACK_LIMIT:
                _cache_tracked.popitem(last=False)
    except Exception:
        _stats['errors'] += 1


def harvest_cache(db, now=None):
    """Status of tracked precache rows, read before cache hygiene purges them.

    One batched SELECT per cleanup tick on the bridge's main thread (never the
    world thread). Statuses, each describing only what was seen:

    - 'used': the worldserver consumed the row (``used_at``; client receipt is
      a separate claim this cannot make), with the database's age at use;
    - 'expired': the bridge saw hygiene's 'expired' status (observed);
    - 'missing_after_ttl': the row vanished after its TTL. Hygiene marks and
      purges an expired row in one pass at a 3600 s TTL, so this is *likely*
      expiry, but a disband, a worldserver restart or a purge after use can
      also remove it: inferred, never confirmed;
    - 'missing_before_ttl': the row vanished before its TTL (disband, restart,
      or a consumption followed by deletion within one tick): fate unknown;
    - 'still_ready': still 'ready' after 24 h of tracking.

    'ready' rows stay tracked. Rows tracked by a bridge process that stopped
    never get an outcome: the report counts them as unresolved.
    """
    if not _enabled:
        return 0
    now = time.monotonic() if now is None else now
    with _tracked_lock:
        pending = list(_cache_tracked.items())
    if not pending:
        return 0
    done = []
    try:
        cursor = db.cursor(dictionary=True)
        found = {}
        ids = [cid for cid, _ in pending]
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            cursor.execute(
                'SELECT id, status, TIMESTAMPDIFF(SECOND, created_at, used_at) AS age_at_use_s, '
                'TIMESTAMPDIFF(SECOND, created_at, expires_at) AS ttl_s '
                f'FROM llm_group_cached_responses WHERE id IN ({", ".join(["%s"] * len(chunk))})', tuple(chunk))
            for row in cursor.fetchall():
                found[int(row['id'])] = row
        for cid, (gen_id, inserted, category, ttl) in pending:
            row = found.get(cid)
            if row is not None and row.get('status') == 'ready' and now - inserted < 24 * 3600:
                continue
            if row is None:
                # Absence alone cannot confirm expiry (disband, restart and
                # cleanup also delete rows); only the TTL splits the two.
                status = 'missing_after_ttl' if ttl and now - inserted >= ttl else 'missing_before_ttl'
            else:
                status = str(row.get('status') or 'unknown')
            record = {'type': 'cache_outcome', 'session': _session_id, 'cache_id': cid, 'gen_id': gen_id,
                      'category': category, 'status': status if status != 'ready' else 'still_ready',
                      'tracked_s': round(now - inserted, 1)}
            if row is not None and row.get('age_at_use_s') is not None:
                record['age_at_use_s'] = int(row['age_at_use_s'])
            _put(record)
            done.append(cid)
        with _tracked_lock:
            for cid in done:
                _cache_tracked.pop(cid, None)
    except Exception:
        _stats['errors'] += 1
        logger.debug('EvalLog: cache harvest failed', exc_info=True)
    return len(done)


_TIMED_OUTCOME_SQL = (
    'SELECT m.id, m.delivered, m.drop_reason, m.delivered_at, '
    'TIMESTAMPDIFF(MICROSECOND, e.created_at, m.delivered_at) AS event_to_delivery_us, '
    'TIMESTAMPDIFF(MICROSECOND, m.delivered_at, e.expires_at) AS deadline_margin_us, '
    'TIMESTAMPDIFF(MICROSECOND, e.created_at, e.expires_at) AS deadline_us '
    'FROM llm_chatter_messages m LEFT JOIN llm_chatter_events e ON e.id = m.event_id WHERE m.id IN ({})')
_PLAIN_OUTCOME_SQL = ('SELECT id, delivered, drop_reason, delivered_at FROM llm_chatter_messages '
                      'WHERE id IN ({})')
_timed_outcomes = True


def harvest_outcomes(db, now=None):
    """Read delivery results for queued lines before ``llm_chatter_messages`` prunes them.

    Called from the bridge's periodic cleanup (main thread, before the prune).
    Returns the number of outcome records written.
    """
    if not _enabled:
        return 0
    now = time.monotonic() if now is None else now
    with _tracked_lock:
        pending = list(_tracked.items())
    if not pending:
        return 0
    written = 0
    try:
        global _timed_outcomes
        cursor = db.cursor(dictionary=True)
        found = {}
        ids = [mid for mid, _ in pending]
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            marks = ', '.join(['%s'] * len(chunk))
            if _timed_outcomes:
                try:
                    cursor.execute(_TIMED_OUTCOME_SQL.format(marks), tuple(chunk))
                except Exception:
                    # Older schema (no events table timestamps): plain outcomes from now on.
                    _timed_outcomes = False
                    logger.debug('EvalLog: timed outcomes unavailable', exc_info=True)
                    cursor = db.cursor(dictionary=True)
            if not _timed_outcomes:
                cursor.execute(_PLAIN_OUTCOME_SQL.format(marks), tuple(chunk))
            for row in cursor.fetchall():
                found[int(row['id'])] = row
        done = []
        for mid, (gen_id, queued) in pending:
            row = found.get(mid)
            if row is not None and int(row.get('delivered') or 0) == 1:
                record = {'type': 'outcome', 'gen_id': gen_id, 'message_id': mid,
                          'delivered': not row.get('drop_reason'), 'drop_reason': row.get('drop_reason') or '',
                          'delivered_at': str(row.get('delivered_at') or ''),
                          'wait_s': round(now - queued, 1)}
                # Same database clock for both ends (second resolution), so these compare reliably.
                for key, name in (('event_to_delivery_us', 'event_to_delivery_ms'),
                                  ('deadline_margin_us', 'deadline_margin_ms'), ('deadline_us', 'deadline_ms')):
                    if row.get(key) is not None:
                        record[name] = int(row[key]) // 1000
                _put(record)
                done.append(mid)
            elif row is None or now - queued > _OUTCOME_GIVE_UP:
                # Gone without a delivery mark (worldserver restart wipes
                # undelivered rows) or never resolved.
                _put({'type': 'outcome', 'gen_id': gen_id, 'message_id': mid, 'delivered': False,
                      'drop_reason': 'row_missing' if row is None else 'never_delivered',
                      'wait_s': round(now - queued, 1)})
                done.append(mid)
        with _tracked_lock:
            for mid in done:
                _tracked.pop(mid, None)
        written = len(done)
    except Exception:
        _stats['errors'] += 1
        logger.debug('EvalLog: outcome harvest failed', exc_info=True)
    return written


def _dispatch_info(label=''):
    try:
        import chatter_surfaces
        current = chatter_surfaces._dispatch.get()
        if current is None:  # engine off or no event: surface from the label alone
            return {'surface': chatter_surfaces.surface_for(label, '').name}
        policy = chatter_surfaces.surface_for(label, current.event_type)
        return {'event_type': current.event_type, 'extra': dict(current.extra or {}),
                'scope': current.scope, 'surface': policy.name}
    except Exception:
        return {}


def _plain(value):
    return isinstance(value, (str, int, float, bool)) or value is None or (
        isinstance(value, (list, tuple)) and all(isinstance(v, (str, int, float, bool)) for v in value))


def _put(record):
    writer = _writer
    if writer is None:
        return
    record.setdefault('v', SCHEMA)
    record.setdefault('ts', datetime.now(timezone.utc).isoformat(timespec='milliseconds'))
    try:
        writer.queue.put_nowait(record)
    except queue.Full:
        _stats['dropped'] += 1


# -- writer ----------------------------------------------------------------------------

class _Writer(threading.Thread):
    """Daily JSONL files; finished days are gzipped; old days pruned."""

    def __init__(self, directory, *, retention_days=30, max_total_mb=1024, compress=True, maxsize=20000):
        super().__init__(name='chatter-evallog', daemon=True)
        self.directory = directory
        self.retention_days = max(1, retention_days)
        self.max_total = max(1, max_total_mb) * 1024 * 1024
        self.compress = compress
        self.queue = queue.Queue(maxsize=maxsize)
        self._halt = threading.Event()
        self._day = None
        self._fh = None
        directory.mkdir(parents=True, exist_ok=True)

    def backlog(self):
        return self.queue.qsize()

    def drain(self, timeout):
        deadline = time.monotonic() + timeout
        while self.queue.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.01)

    def stop(self, timeout):
        self.drain(timeout)
        self._halt.set()
        self.join(timeout)

    def run(self):
        self._prune(datetime.now(timezone.utc).strftime('%Y%m%d'))
        while not self._halt.is_set() or not self.queue.empty():
            try:
                record = self.queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._write(record)
                _stats['written'] += 1
            except Exception:
                _stats['errors'] += 1
                logger.debug('EvalLog: write failed', exc_info=True)
            finally:
                if self.queue.empty() and self._fh:
                    self._fh.flush()
                self.queue.task_done()
        if self._fh:
            self._fh.close()

    def _write(self, record):
        day = record['ts'][:10].replace('-', '')
        if day != self._day:
            self._roll(day)
        self._fh.write(json.dumps(record, ensure_ascii=False, default=str, separators=(',', ':')) + '\n')

    def _roll(self, day):
        previous = self._day
        if self._fh:
            self._fh.close()
        self._day = day
        self._fh = open(self.directory / f'{_PREFIX}{day}.jsonl', 'a', encoding='utf-8')
        if previous and self.compress:
            self._gzip(self.directory / f'{_PREFIX}{previous}.jsonl')
        self._prune(day)

    @staticmethod
    def _gzip(path):
        if not path.exists():
            return
        target = path.with_suffix('.jsonl.gz')
        with open(path, 'rb') as src, gzip.open(target, 'ab') as dst:
            shutil.copyfileobj(src, dst)
        path.unlink()

    def _prune(self, today):
        files = sorted(self.directory.glob(f'{_PREFIX}*.jsonl*'))
        cutoff = (datetime.strptime(today, '%Y%m%d') - timedelta(days=self.retention_days)).strftime('%Y%m%d')
        current = f'{_PREFIX}{today}.jsonl'
        keep = []
        for path in files:
            day = path.name[len(_PREFIX):len(_PREFIX) + 8]
            if day < cutoff and path.name != current:
                path.unlink(missing_ok=True)
            else:
                keep.append(path)
        total = sum(p.stat().st_size for p in keep)
        for path in keep:  # oldest first
            if total <= self.max_total or path.name == current:
                break
            total -= path.stat().st_size
            path.unlink(missing_ok=True)
        if self.compress:  # a day left uncompressed by a crash or restart
            for path in keep:
                if path.exists() and path.suffix == '.jsonl' and path.name != current:
                    self._gzip(path)
