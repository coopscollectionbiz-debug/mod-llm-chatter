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
               before the row is pruned: delivered, or ``drop_reason``.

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

SCHEMA = 1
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
    'LLMChatter.PlayerChat.ConversationalWho', 'LLMChatter.Dialogue.FallbackEnable',
)

_enabled = False
_sample = 1.0
_redact_whispers = True
_session_id = ''
_writer = None
_stats = {'written': 0, 'dropped': 0, 'errors': 0, 'unsampled': 0}
_tracked = OrderedDict()   # message_id -> (gen_id, queued_monotonic)
_tracked_lock = threading.Lock()
_local = threading.local()


# -- configuration -------------------------------------------------------------

def configure(config):
    """Read settings once at bridge start. Safe to call again (tests)."""
    global _enabled, _sample, _redact_whispers, _session_id, _writer
    shutdown()
    _enabled = str(config.get('LLMChatter.EvalLog.Enable', '0')).strip() == '1'
    if not _enabled:
        return
    try:
        _sample = min(100.0, max(0.0, float(config.get('LLMChatter.EvalLog.SamplePercent', 100)))) / 100.0
        _redact_whispers = str(config.get('LLMChatter.EvalLog.RedactWhispers', '1')).strip() == '1'
        directory = str(config.get('LLMChatter.EvalLog.Dir', '') or '').strip()
        if not directory:
            request_log = str(config.get('LLMChatter.RequestLog.Path', '/logs/llm_requests.jsonl'))
            directory = str(Path(request_log).parent / 'eval')
        _writer = _Writer(Path(directory),
                          retention_days=int(config.get('LLMChatter.EvalLog.RetentionDays', 30)),
                          max_total_mb=int(config.get('LLMChatter.EvalLog.MaxTotalMB', 1024)),
                          compress=str(config.get('LLMChatter.EvalLog.Compress', '1')).strip() == '1')
        _writer.start()
    except Exception:
        logger.error('EvalLog: disabled, setup failed', exc_info=True)
        _enabled = False
        return
    _session_id = uuid.uuid4().hex[:12]
    _put({'type': 'session', 'session': _session_id, 'code_version': _code_version(),
          'settings': {k.replace('LLMChatter.', ''): str(config[k]) for k in _SESSION_KEYS if k in config},
          'sample_percent': _sample * 100, 'redact_whispers': _redact_whispers})
    logger.info('EvalLog enabled -> %s (sample %d%%)', _writer.directory, int(_sample * 100))


def enabled():
    return _enabled


def stats():
    out = dict(_stats)
    out['queue'] = _writer.backlog() if _writer else 0
    with _tracked_lock:
        out['awaiting_outcome'] = len(_tracked)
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
        cursor = db.cursor(dictionary=True)
        found = {}
        ids = [mid for mid, _ in pending]
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            cursor.execute(
                'SELECT id, delivered, drop_reason, delivered_at FROM llm_chatter_messages '
                f'WHERE id IN ({", ".join(["%s"] * len(chunk))})', tuple(chunk))
            for row in cursor.fetchall():
                found[int(row['id'])] = row
        done = []
        for mid, (gen_id, queued) in pending:
            row = found.get(mid)
            if row is not None and int(row.get('delivered') or 0) == 1:
                _put({'type': 'outcome', 'gen_id': gen_id, 'message_id': mid,
                      'delivered': not row.get('drop_reason'), 'drop_reason': row.get('drop_reason') or '',
                      'delivered_at': str(row.get('delivered_at') or ''),
                      'wait_s': round(now - queued, 1)})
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
