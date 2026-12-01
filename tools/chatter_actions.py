"""Requested bot actions on whispers (LLMChatter.Actions.Enable).

A real player's whisper to a playerbot can ask it to *do* something. This
module decides whether it does, and if so writes one typed request row for
the worldserver (``LLMChatterAction.cpp``), which owns every game effect.

Pipeline, cheapest first:

1. ``lexical_gate``: no action words, a status statement ("I've got water,
   thanks") or the action words only inside a quotation -> no action and no
   model call.
2. ``classify``: the quick-analyze model maps the whisper to one of a small
   typed set of intents, returned as JSON.
3. ``reconcile``: the model's answer is kept only if it is well formed and
   consistent with the words actually used (it can narrow "both" to the item
   that was named, never add an item nobody asked for).

The stored row carries no spell, item, target or count: the requester and bot
come from the whisper event the worldserver bound to the exact pair.
"""

from dataclasses import dataclass
import json
import logging
import re

logger = logging.getLogger(__name__)

INTENTS = ('none', 'heal_requester', 'provide_supplies')
SUPPLY_CHOICES = ('food', 'water', 'both')


@dataclass(frozen=True)
class ActionIntent:
    intent: str = 'none'
    supplies: str = 'none'
    reason: str = ''

    @property
    def is_action(self):
        return self.intent != 'none'


NO_ACTION = ActionIntent()

_HEAL = re.compile(
    r"\b(heals?|healing|top(?:ped)?\s+(?:me\s+)?(?:off|up)|top\s+me|patch(?:ing)?\s+me\s+up|fix(?:ing)?\s+me\s+up"
    r"|(?:my\s+)?(?:hp|health))\b")
_FOOD = re.compile(r"\b(food|eat|eats|bread|biscuits?|muffins?|cakes?|strudels?|snacks?|grub|rolls?)\b")
_WATER = re.compile(r"\b(water|waters|drinks?|thirsty)\b")
_GENERIC_SUPPLY = re.compile(r"\b(conjure[ds]?|refreshments?|mage\s+table|supplies)\b")
# Statements about what the speaker already has or does not need.
_STATUS = re.compile(
    r"^(?:i(?:'ve| have)\s+(?:got|already)|i\s+(?:already|got|have)\b|i'm\s+(?:good|fine|full|set|ok)"
    r"|im\s+(?:good|fine|full|set)|no\s+(?:need|thanks)|nah\b|got\s+(?:it|some|plenty)\b"
    r"|(?:already|still)\s+(?:have|got)\b)")
# The speaker offering the bot something ("want some water?", "you need food?").
_OFFER = re.compile(
    r"^(?:(?:hey|yo|so)[\s,]+)?(?:do\s+)?(?:(?:you|u)\s+)?(?:want|wanna|(?<=you )need|(?<=u )need)\s+"
    r"(?:(?:some|any|a|an|more|extra|my)\s+)?(?:food|water|drinks?|bread|heals?|healing)\b")
_REQUEST_LEAD = re.compile(
    r"^(?:(?:hey|yo|hi|oi|ok|okay|so)[\s,]+)?(?:pl(?:ea)?se?|pls|plz|can|could|would|will|may|mind|got|any"
    r"|need|i\s+need|i\s+could\s+use|i'd\s+(?:like|love)|gimme|give|toss|throw|hook|spare|heal|top|patch"
    r"|conjure|make|how\s+about|some)\b")
# "heal the tank", "top off Bob": somebody other than the speaker.
_HEAL_OTHER = re.compile(
    r"\b(?:heal|top\s+off|top\s+up|patch\s+up)\s+(?!(?:me|myself|pls|plz|please|now|real|quick|up|a\s+bit"
    r"|again|off|when)\b)[a-z]")
# "drinks pls", "food and water please": a bare ask ending in a politeness word.
_POLITE_TAIL = re.compile(r"\b(?:pls|plz|please|ty|thx)\s*[.!]*$")
_QUOTED = re.compile(r"\"[^\"]*\"|“[^”]*”|'[^']{6,}'")


def actions_enabled(config):
    return (str(config.get('LLMChatter.Actions.Enable', '0')) == '1'
            and str(config.get('LLMChatter.Whisper.Enable', '0')) == '1')


def _norm(message):
    return re.sub(r'\s+', ' ', (message or '').strip().casefold().replace('’', "'"))


def mentioned_supplies(text):
    """Item kinds the words actually name: 'food', 'water', 'both', or None."""
    food, water = bool(_FOOD.search(text)), bool(_WATER.search(text))
    if food and water:
        return 'both'
    return 'food' if food else 'water' if water else None


def lexical_gate(message):
    """Return (could_be_request, reason). Never says *yes* on its own."""
    text = _norm(message)
    if not text:
        return False, 'empty'
    unquoted = _QUOTED.sub(' ', text)
    has_cue = bool(_HEAL.search(unquoted) or _FOOD.search(unquoted) or _WATER.search(unquoted)
                   or _GENERIC_SUPPLY.search(unquoted))
    if not has_cue:
        quoted_cue = unquoted != text and (_HEAL.search(text) or _FOOD.search(text) or _WATER.search(text))
        return False, 'quoted' if quoted_cue else 'no_action_words'
    if _STATUS.match(text):
        return False, 'status_statement'
    if _OFFER.match(text):
        return False, 'offer_to_bot'
    if '?' not in text and not _REQUEST_LEAD.match(text) and not _POLITE_TAIL.search(text):
        return False, 'not_a_request'
    return True, 'candidate'


_PROMPT = """You classify one private whisper from a player to a game companion.
Decide whether the player is asking the companion, right now, to do one of these:
- heal_requester: heal the player who is speaking (for example "can you top me off?", "heal me pls").
- provide_supplies: hand the speaker conjured food and/or water (for example "got any water?", "can I get food?").
Otherwise the intent is none. It is none when the player:
- states what they have or don't need ("I've got water, thanks", "I'm full"),
- offers something to the companion ("want some water?", "you need food?"),
- talks about, quotes or jokes about a request without making one ("he kept asking 'can you top me off?'"),
- asks for something to happen to someone else ("heal the tank"),
- asks a general question ("do mages make food?").
For provide_supplies, supplies is exactly what was asked for: "food", "water", or "both" when both are asked for.
Reply with JSON only: {{"intent": "none|heal_requester|provide_supplies", "supplies": "none|food|water|both"}}

Whisper: {message}"""


def build_prompt(message):
    return _PROMPT.format(message=json.dumps((message or '')[:300], ensure_ascii=False))


def parse_model_reply(raw):
    """Strictly parse the classifier JSON; anything unexpected is no action."""
    if not raw:
        return ActionIntent(reason='no_model_reply')
    match = re.search(r'\{.*\}', str(raw), re.S)
    if not match:
        return ActionIntent(reason='not_json')
    try:
        data = json.loads(match[0])
    except ValueError:
        return ActionIntent(reason='not_json')
    if not isinstance(data, dict):
        return ActionIntent(reason='not_json')
    intent = str(data.get('intent', 'none')).strip().lower()
    supplies = str(data.get('supplies', 'none') or 'none').strip().lower()
    if intent not in INTENTS:
        return ActionIntent(reason='unknown_intent')
    if intent == 'provide_supplies':
        if supplies not in SUPPLY_CHOICES:
            return ActionIntent(reason='bad_supplies')
        return ActionIntent(intent, supplies, 'model')
    if intent == 'heal_requester':
        return ActionIntent(intent, 'none', 'model')
    return ActionIntent(reason='model_none')


def reconcile(message, proposed):
    """Keep the model's intent only where the whisper's own words support it."""
    if not proposed.is_action:
        return proposed
    text = _QUOTED.sub(' ', _norm(message))
    if proposed.intent == 'heal_requester':
        if not _HEAL.search(text):
            return ActionIntent(reason='heal_not_mentioned')
        return ActionIntent(reason='heal_for_someone_else') if _HEAL_OTHER.search(text) else proposed
    named = mentioned_supplies(text)
    if named is None:
        # "conjure me something": the model's reading stands.
        return proposed if _GENERIC_SUPPLY.search(text) else ActionIntent(reason='supplies_not_mentioned')
    wanted = {'food', 'water'} if proposed.supplies == 'both' else {proposed.supplies}
    allowed = {'food', 'water'} if named == 'both' else {named}
    kept = wanted & allowed
    if not kept:
        return ActionIntent(reason='supplies_mismatch')
    return ActionIntent('provide_supplies', 'both' if len(kept) == 2 else kept.pop(), 'model')


def classify(client, config, message):
    """Typed intent for one whisper; NO_ACTION when unsure or unavailable."""
    ok, reason = lexical_gate(message)
    if not ok:
        return ActionIntent(reason=reason)
    from chatter_llm import quick_llm_analyze
    try:
        raw = quick_llm_analyze(client, config, build_prompt(message), max_tokens=40,
                                label='bot_action_intent')
    except Exception:
        logger.warning('action intent classification failed', exc_info=True)
        return ActionIntent(reason='model_error')
    return reconcile(message, parse_model_reply(raw))


def queue_action(db, *, event_id, requester_guid, bot_guid, audience, action, config):
    """Insert the typed request once per whisper event. True if this call stored it."""
    expiry = max(3, min(60, int(config.get('LLMChatter.Actions.RequestExpirySeconds', 15))))
    with db.cursor() as cursor:
        cursor.execute(
            """INSERT IGNORE INTO llm_chatter_bot_actions
               (event_id, requester_guid, bot_guid, audience, intent, supplies, expires_at)
               VALUES (%s, %s, %s, %s, %s, %s, NOW(6) + INTERVAL %s SECOND)""",
            (event_id, requester_guid, bot_guid, audience.encode('utf-8'), action.intent,
             action.supplies, expiry))
        stored = cursor.rowcount == 1
    db.commit()
    return stored
