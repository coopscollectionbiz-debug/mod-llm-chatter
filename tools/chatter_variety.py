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
                 "ready to go whenever you are", "i was getting bored"),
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
