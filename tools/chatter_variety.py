"""Realm-wide variety for formulaic group lines (greeting, welcome, farewell).

Production review (Nov 7–27, 2026, 571 greetings / 571 farewells):
81% of greetings started with "let's", the "let's just get this done / over
with" family was about 21%, and only half the greetings and 39% of farewells
were distinct. Two causes: the greeting prompt's own example ("Sure, let's
get this over with") was copied, and bots joining together saw each other's
near-identical greetings and echoed them.

This module keeps a short in-process memory of recent lines per kind (all
groups), gives prompts a "recently said" note, and flags a draft that repeats
recent wording or a stock line so the caller can regenerate it once.
"""

from collections import deque
import re
import threading

KINDS = ('greeting', 'welcome', 'farewell')
_RECENT = {kind: deque(maxlen=40) for kind in KINDS}
_lock = threading.Lock()

# Stock lines seen most in production, as normalised fragments.
STOCK = {
    'greeting': ("lets just get this done", "lets get this over with", "lets just get this over with",
                 "lets get this done", "lets see what trouble we can find", "lets get this party started",
                 "ready to go whenever you are", "i was getting bored",
                 # gpt-6-luna's stock greetings on the replay (5/9 raid lines).
                 "ready when you are", "ready whenever you are", "sorting my bags"),
    'welcome': ("lets see what kind of trouble we can find", "looks like we got some fresh faces",
                "welcome aboard", "glad to have you", "the gangs all here", "more company"),
    'farewell': ("catch you all later", "gg all catch ya later", "gg all catch you later",
                 "gotta log off catch you", "good luck out there", "good luck with the rest"),
}


def normalise(text):
    text = (text or '').casefold().replace("'", '').replace('’', '')
    return ' '.join(re.sub(r'[^a-z0-9 ]+', ' ', text).split())


def _opener(norm, words=2):
    return ' '.join(norm.split()[:words])


def note(kind, text):
    """Remember a line that is going out."""
    if kind not in _RECENT or not text:
        return
    with _lock:
        _RECENT[kind].append(normalise(text))


def recent(kind, limit=6):
    with _lock:
        return list(_RECENT.get(kind, ()))[-limit:]


def stale_reason(kind, text):
    """Why ``text`` would repeat recent or stock wording, or ''."""
    norm = normalise(text)
    if not norm or kind not in _RECENT:
        return ''
    if any(stock in norm for stock in STOCK.get(kind, ())):
        return 'stock'
    with _lock:
        lines = list(_RECENT[kind])
    if norm in lines:
        return 'repeat'
    window = lines[-8:]
    opener = _opener(norm)
    if len(norm.split()) > 2 and sum(1 for line in window if _opener(line) == opener) >= 2:
        return 'same_opener'
    return ''


def prompt_note(kind):
    """Lines to add to a prompt so the model avoids recent and stock wording."""
    lines = recent(kind)
    out = ['Use your own words. Do not open with "let\'s" by habit, and avoid stock lines '
           'like "let\'s get this done", "let\'s get this over with" or "catch you all later".']
    if lines:
        out.append('Other players recently said these in the same situation. Do not reuse their wording '
                   'or how they start:')
        out.extend(f'- {line}' for line in lines)
    return '\n'.join(out)


def retry_note(draft):
    return (f'\nYour first draft was: {draft!r}. That sounds like what others just said. '
            f'Write a different line in your own voice.')


def with_variety(kind, message, regenerate):
    """Return a line that does not repeat recent/stock wording, or ''.

    ``regenerate(extra_note)`` makes one more attempt and returns the cleaned
    message or ''. A second stale draft is accepted unless it repeats a recent
    line exactly (then silence: another bot just said it).
    """
    reason = stale_reason(kind, message)
    if reason:
        _count(kind, reason)
        retry = ''
        try:
            retry = regenerate(retry_note(message)) or ''
        except Exception:
            retry = ''
        if retry:
            message = retry
        if stale_reason(kind, message) == 'repeat':
            _count(kind, 'dropped')
            return ''
    note(kind, message)
    return message


def add_to_prompt(prompt, extra):
    """Append text to a prompt string or PromptParts user part."""
    if hasattr(prompt, 'user_prompt'):
        return type(prompt)(prompt.user_prompt + extra, prompt.system_prompt)
    return f'{prompt}{extra}'


def _count(kind, reason):
    try:
        from chatter_metrics import record_skip
        record_skip(f'variety.{kind}.{reason}')
    except Exception:
        pass


def reset():
    """Tests."""
    with _lock:
        for queue in _RECENT.values():
            queue.clear()
        _greetings.clear()
        _bursts.clear()


# -- greeting crowd limit ----------------------------------------------------------
#
# Production (Nov 7-27): 72% of party-join moments produced greetings from
# several bots within 8 s, up to 18 at once when a raid formed. Real players
# joining together rarely all say hello. Bots past the limit join quietly
# (traits and memories are still set up) and skip the hidden farewell too.

_GREETING_WINDOW_SECONDS = 60
# A raid filling up over several minutes stayed under the per-minute limit and
# still heard ten join lines in three minutes (live 2026-12-02), so join chatter
# also has a longer budget.
_GREETING_LONG_WINDOW_SECONDS = 300
_greetings = {}  # group_id -> deque of monotonic times


def greeting_slot(group_id, config=None, now=None):
    """True if another bot may greet this group now (and records it)."""
    import time
    try:
        limit = int((config or {}).get('LLMChatter.GroupChatter.GreetingsPerMinute', 3))
    except (TypeError, ValueError):
        limit = 3
    try:
        long_limit = int((config or {}).get('LLMChatter.GroupChatter.GreetingsPerFiveMinutes', 4))
    except (TypeError, ValueError):
        long_limit = 4
    if limit <= 0:
        return True
    now = time.monotonic() if now is None else now
    with _lock:
        times = _greetings.setdefault(int(group_id or 0), deque())
        while times and now - times[0] >= _GREETING_LONG_WINDOW_SECONDS:
            times.popleft()
        recent = sum(1 for t in times if now - t < _GREETING_WINDOW_SECONDS)
        if recent >= limit or (long_limit > 0 and len(times) >= long_limit):
            allowed = False
        else:
            times.append(now)
            allowed = True
        if len(_greetings) > 4096:  # bounded: drop idle groups
            for key in [k for k, v in _greetings.items() if not v][:1024]:
                _greetings.pop(key, None)
    if not allowed:
        _count('greeting', 'crowd_limit')
    return allowed


# -- callout bursts ------------------------------------------------------------------
#
# Production: 27% of low-health and 16% of out-of-mana moments had several
# bots calling out within 8 s, up to 7 at once (raid AoE). Two short calls
# carry the information; the rest is noise.

_bursts = {}  # key -> deque of monotonic times


def burst_slot(key, limit, window_seconds, now=None):
    """True if another line for ``key`` fits in the window (and records it)."""
    import time
    if limit <= 0:
        return True
    now = time.monotonic() if now is None else now
    with _lock:
        times = _bursts.setdefault(key, deque())
        while times and now - times[0] >= window_seconds:
            times.popleft()
        if len(times) >= limit:
            return False
        times.append(now)
        if len(_bursts) > 8192:
            for stale in [k for k, v in _bursts.items() if not v][:2048]:
                _bursts.pop(stale, None)
        return True


def callout_slot(group_id, config=None, now=None):
    try:
        limit = int((config or {}).get('LLMChatter.GroupChatter.CalloutsPer10s', 2))
    except (TypeError, ValueError):
        limit = 2
    allowed = burst_slot(('callout', int(group_id or 0)), limit, 10.0, now=now)
    if not allowed:
        _count('callout', 'burst_limit')
    return allowed
