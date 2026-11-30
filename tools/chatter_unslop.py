"""Chat-line "unslop": remove AI writing tells from bot chat and from prompts.

Adapted from the unslop writing rules (rule ids in brackets) for in-game
chat, where a bot must read like a player typing, not an assistant:

- clean(): deterministic, meaning-preserving fixes applied to every line
  before it is queued. It normalises dashes [13] and curly quotes [19],
  strips chatbot openers and closers [20, 22], shortens filler [23] and
  swaps fancy words for plain ones [31].
- tells(): what is still obviously AI after cleaning: AI vocabulary [7],
  "serves as"/"stands as" [8], "not just X, but Y" [9], sycophancy [22],
  generic conclusions [25], assistant self-reference. Hard tells or two soft
  tells reject the line (silence beats an assistant-sounding bot).
- unslop_prompt(): the same dash/quote normalisation for outgoing prompts,
  so the model is not shown the style it should avoid.

Rules for documents (headings, bold, lists, UI copy) do not apply to chat
and are not used. WoW links (|H...|h[...]|h) are never modified.
"""

import re

_LINK = re.compile(r'(\|c[0-9a-fA-F]{8}\|H[^|]*\|h\[[^\]]*\]\|h\|r|\|H[^|]*\|h\[[^\]]*\]\|h)')

_DASHES = (
    (re.compile(r'\s*[—―]\s*'), ', '),       # em dash / horizontal bar
    (re.compile(r'\s+–\s+'), ', '),                # spaced en dash used as a dash
    (re.compile(r'(?<=\w)\s+-{1,2}\s+(?=\w)'), ', '),   # spaced hyphen / double hyphen as a dash
)
_QUOTES = {'‘': "'", '’': "'", '‚': "'", '‛': "'",
           '“': '"', '”': '"', '„': '"', '…': '...'}

_OPENER = re.compile(
    r"^\s*(?:certainly|of course|absolutely|great question|good question|excellent question|"
    r"happy to help|glad to help|i'?d be happy to help|sure thing)\s*[!,.:]+\s*", re.I)
_CLOSER = re.compile(
    r"[\s,]*(?:i hope (?:this|that) helps|hope (?:this|that) helps|let me know if [^.!?]*|"
    r"feel free to [^.!?]*|happy to help|glad i could help)[.!]*\s*$", re.I)
_FILLER = (
    (re.compile(r'\bin order to\b', re.I), 'to'),
    (re.compile(r'\bdue to the fact that\b', re.I), 'because'),
    (re.compile(r"\b(?:it is|it's) (?:important|worth) (?:to note|noting) that\s*", re.I), ''),
    (re.compile(r'\butili[sz](e|es|ed|ing)\b', re.I), lambda m: 'us' + m.group(1)),
    (re.compile(r'^additionally,\s*', re.I), 'also '),
)

_HARD = re.compile(
    r"\b(as an ai|language model|ai assistant|how (?:can|may) i (?:help|assist)|i'?m here to help|"
    r"you'?re absolutely right|great question)\b", re.I)
_SOFT_WORDS = re.compile(
    r"\b(delve[sd]?|delving|tapestry|testament|vibrant|intricate|pivotal|showcas(?:e|es|ed|ing)|"
    r"underscor(?:e|es|ed|ing)|foster(?:s|ed|ing)?|garner(?:s|ed)?|enduring|crucial|interplay|"
    r"embark(?:s|ed|ing)?|bustling|beacon|unwavering|camaraderie|indeed)\b", re.I)
_SOFT_PHRASES = re.compile(
    r"\b((?:serves|stands) as|not (?:just|only) [^,.!?]{1,40},? but(?: also)?|a testament to|"
    r"in conclusion|the future looks bright|let'?s dive in|journey together)\b", re.I)


def _keep_case(match, replacement):
    """Keep a leading capital ("In order to" -> "To")."""
    if replacement and match.group(0)[:1].isupper():
        return replacement[:1].upper() + replacement[1:]
    return replacement


def _outside_links(text, fn):
    parts = _LINK.split(text or '')
    return ''.join(part if _LINK.fullmatch(part) else fn(part) for part in parts)


def _normalise(part):
    for old, new in _QUOTES.items():
        part = part.replace(old, new)
    for pattern, repl in _DASHES:
        part = pattern.sub(repl, part)
    return part


def clean(text):
    """Return ``(cleaned, fixes)``. Never changes meaning; never raises."""
    if not text:
        return text, []
    fixes = []
    original = text

    def fix(part):
        before = part
        part = _normalise(part)
        if part != before:
            fixes.append('punctuation')
        for pattern, repl in _FILLER:
            new = pattern.sub(lambda m, r=repl: _keep_case(m, r(m) if callable(r) else r), part)
            if new != part:
                fixes.append('filler')
                part = new
        return part

    try:
        text = _outside_links(text, fix)
        stripped = _OPENER.sub('', text, count=1)
        if stripped != text and stripped.strip():
            fixes.append('opener')
            text = stripped
        stripped = _CLOSER.sub('', text, count=1)
        if stripped != text and stripped.strip():
            fixes.append('closer')
            text = stripped.rstrip(' ,;')
        text = re.sub(r'\s{2,}', ' ', text).strip()
        text = re.sub(r'\s+([,.!?])', r'\1', text)
        text = re.sub(r',{2,}', ',', text)
        # A removed filler lead-in ("It is worth noting that the boss...")
        # keeps the line's capital; after a stripped opener ("Of course,
        # follow me") the rest keeps the model's own casing.
        if (text and 'filler' in fixes and 'opener' not in fixes
                and original.lstrip()[:1].isupper() and text[:1].islower()):
            text = text[:1].upper() + text[1:]
        return (text or original), fixes
    except Exception:
        return original, []


def tells(text):
    """Remaining AI tells in ``text``: list of (kind, phrase)."""
    if not text:
        return []
    plain = _LINK.sub(' ', text)
    found = [('hard', m.group(0)) for m in _HARD.finditer(plain)]
    found += [('soft', m.group(0)) for m in _SOFT_WORDS.finditer(plain)]
    found += [('soft', m.group(0)) for m in _SOFT_PHRASES.finditer(plain)]
    return found


def verdict(text, reject_soft=2):
    """'' to keep, or a reason to reject the line."""
    found = tells(text)
    if any(kind == 'hard' for kind, _ in found):
        return 'assistant_tell'
    if reject_soft and sum(1 for kind, _ in found if kind == 'soft') >= reject_soft:
        return 'ai_style_tells'
    return ''


def unslop_prompt(text):
    """Dash and quote normalisation for prompt text (links and DATA records untouched).

    DATA lines are quoted game data: "Expert First Aid - Under Wraps" is an
    item name, and rewriting its dash to a comma changed the name the model
    was given (knowledge audit 2026-11-29).
    """
    if not text:
        return text
    return '\n'.join(line if line.lstrip().startswith('{"kind"') else _outside_links(line, _normalise)
                     for line in text.split('\n'))


STYLE_RULE = ('CHAT STYLE: type like a player in game chat. No em dashes. No assistant phrases '
              '(certainly, of course, happy to help, let me know, hope this helps) and no flattery '
              '(great question). No showy words (delve, tapestry, testament, vibrant, intricate, crucial, '
              'showcase). No "not just X, but Y". Say it plainly.')

_enabled = False
_reject_soft = 2


def configure(config, engine_enabled=True):
    global _enabled, _reject_soft
    _enabled = bool(engine_enabled) and str(config.get('LLMChatter.Unslop.Enable', '1')).strip() == '1'
    _reject_soft = max(0, int(config.get('LLMChatter.Unslop.RejectSoftTells', 2)))
    return _enabled


def enabled():
    return _enabled


def process_line(text):
    """Clean one outgoing chat line. Returns ``(text, reject_reason, fixes)``."""
    if not _enabled or not text:
        return text, '', []
    cleaned, fixes = clean(text)
    return cleaned, verdict(cleaned, _reject_soft), fixes
