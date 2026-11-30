"""Local (no model, no network) answer-form check, staging pass 2 prototype. Not wired into the bridge.

Tuned on the v1-v3 benchmark only; v4 is scored once, separately. Adds one
signal to the shipped resolver: a wh-question gets an answer of the expected
form (a place for where/how-do-I-get, a number for what-level/how-long, a
role for who), in a short declarative line that does not read as the
speaker's own aside.
"""

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from chatter_social import line_resolves, shape_line  # noqa: E402

_WORD = re.compile(r"[a-z0-9']+")
_LOC = {'by', 'near', 'next', 'inside', 'outside', 'behind', 'past', 'across', 'upstairs', 'downstairs', 'up',
        'down', 'top', 'floor', 'stairs', 'hill', 'square', 'district', 'quarter', 'dock', 'docks', 'tram',
        'boat', 'portal', 'gate', 'gates', 'tower', 'left', 'right', 'north', 'south', 'east', 'west', 'canal'}
_APPROX = {'like', 'around', 'about', 'couple', 'few', 'roughly', 'maybe'}
_ROLE = {'guy', 'npc', 'vendor', 'trainer', 'innkeeper', 'banker', 'blacksmith', 'master'}
# Lines that open like the speaker's own aside, not an answer to someone else.
_ASIDE_OPEN = {'i', 'im', "i'm", 'my', 'me', 'we', 'got', 'just', 'brb', 'lol', 'this', 'that', 'someone',
               'anyone', 'guild', 'at', 'same', 'ty', 'thanks', 'gz', 'grats', 'also'}
_ASIDE_WORD = {'brb', 'lol', 'afk', 'tbh', 'finally', 'tonight', 'laggy', 'work', 'insane', 'boring', 'rough'}
_POLAR_LEAD = {'definitely', 'absolutely', 'totally', 'sure'}


def _qtype(words):
    text = ' '.join(words)
    if 'where' in words or re.search(r'\bhow (do|can) (i|you|we) get\b', text):
        return 'loc'
    if re.search(r'\b(what level|how long|how many|how much|what lvl)\b', text):
        return 'num'
    if words and words[0] == 'who':
        return 'role'
    return ''


def answer_form(pending_text, later_text):
    p = _WORD.findall((pending_text or '').lower())
    words = _WORD.findall((later_text or '').lower())
    if not words or len(words) > 12:
        return False
    kind = _qtype(p)
    if not kind or words[0] in _ASIDE_OPEN or _ASIDE_WORD & set(words):
        return False
    numeric = any(w.isdigit() or re.fullmatch(r'\d+ish', w) for w in words) or bool(_APPROX & set(words[:2]))
    if '?' in later_text and not numeric:
        return False
    if kind == 'num':
        return numeric
    if kind == 'role':
        return bool(_ROLE & set(words)) or words[0] == 'the'
    return bool(_LOC & set(words)) or bool(_ROLE & set(words)) or ',' in later_text and len(words) <= 4


def local_resolves(case):
    pending, later = shape_line(case['pending']), shape_line(case['later'])
    if case['same_speaker']:
        return line_resolves(pending, 7, later, 7)
    words = _WORD.findall(case['later'].lower())
    if words and words[0] in _ASIDE_OPEN | {'yes', 'yep', 'yeah'} and _ASIDE_WORD & set(words):
        return False          # "yes!! finally got my mount": a yes-led aside
    if pending.polar and words and words[0] in _POLAR_LEAD:
        return True
    if answer_form(case['pending'], case['later']):
        return True
    if not later.question and _ASIDE_WORD & set(words):
        return False          # an evaluative aside sharing topic words
    return line_resolves(pending, 7, later, 8)
