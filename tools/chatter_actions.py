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

INTENTS = ('none', 'heal_requester', 'provide_supplies', 'provide_healthstone', 'open_portal', 'buff_requester')
# Requested buffs (LLMChatterActionPolicy.h ParseBuff) and the words players use. Paladin
# blessings are deliberately absent: Playerbots' own blessing loop would overwrite them.
BUFFS = {
    'fortitude': (r'fort', r'fortitude', r'stam(?:ina)?\s+buff', r'pw:?\s?f'),
    'arcane_intellect': (r'ai', r'int', r'intellect', r'arcane\s+int(?:ellect)?'),
    'mark_of_the_wild': (r'motw', r'gotw', r'mark\s+of\s+the\s+wild', r'gift\s+of\s+the\s+wild'),
    'shadow_protection': (r'shadow\s+prot(?:ection)?', r'shadow\s+res(?:ist)?\s+buff'),
    'thorns': (r'thorns',),
}
_BUFF_RES = {key: re.compile(r'\b(?:' + '|'.join(aliases) + r')\b') for key, aliases in BUFFS.items()}
_ANY_BUFF = re.compile(r'\b(?:buff|buffs|rebuff)\b')
SUPPLY_CHOICES = ('food', 'water', 'both')
# Portal destinations the worldserver knows (LLMChatterActionPolicy.h ParseDestination), with the
# names players actually type. Short aliases only count next to a portal word.
DESTINATIONS = {
    'stormwind': (r'storm\s?wind', r'sw'),
    'ironforge': (r'iron\s?forge', r'(?<=to )if', r'(?<=for )if'),
    'darnassus': (r'darnassus', r'darn'),
    'exodar': (r'exodar', r'exo'),
    'theramore': (r'theramore',),
    'orgrimmar': (r'orgrimmar', r'orgri', r'org'),
    'undercity': (r'under\s?city', r'uc'),
    'thunder_bluff': (r'thunder\s?bluff', r'tb'),
    'silvermoon': (r'silvermoon(?:\s+city)?', r'smc'),
    'stonard': (r'stonard',),
    'shattrath': (r'shattrath', r'shatt?'),
    'dalaran': (r'dalaran', r'dala?'),
}
_DESTINATION_RES = {key: re.compile(r'\b(?:' + '|'.join(aliases) + r')\b') for key, aliases in DESTINATIONS.items()}


@dataclass(frozen=True)
class ActionIntent:
    intent: str = 'none'
    supplies: str = 'none'
    reason: str = ''
    destination: str = 'none'
    buff: str = 'none'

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
# Warlock healthstones ("cookie" is the usual nickname; "hs" is left out, it also means hearthstone).
_HEALTHSTONE = re.compile(r"\b(health\s?stones?|cookies?|lock\s+cookies?|warlock\s+cookies?)\b")
_PORTAL = re.compile(r"\b(portals?|port|ports|tp|teleport)\b")
_BUFF_CUE = re.compile(r"\b(buffs?|rebuff|fort|fortitude|stam(?:ina)?\s+buff|ai|int|intellect|motw|gotw|mark\s+of\s+the\s+wild"
                       r"|gift\s+of\s+the\s+wild|shadow\s+prot(?:ection)?|thorns)\b")
# "fort the tank", "buff Bob": somebody other than the speaker.
_BUFF_OTHER = re.compile(
    r"\b(?:buff|fort|motw|ai|int|thorns)\s+(?:the|him|her|them|my\s+\w+|our\s+\w+|everyone|everybody|tank|healer"
    r"|group|party|raid|[a-z]+'s)\b")
# Statements about what the speaker already has or does not need.
_STATUS = re.compile(
    r"^(?:i(?:'ve| have)\s+(?:got|already)|i\s+(?:already|got|have)\b|i'm\s+(?:good|fine|full|set|ok)"
    r"|im\s+(?:good|fine|full|set)|no\s+(?:need|thanks)|nah\b|got\s+(?:it|some|plenty)\b"
    r"|(?:already|still)\s+(?:have|got)\b)")
# The speaker offering the bot something ("want some water?", "you need food?").
_OFFER = re.compile(
    r"^(?:(?:hey|yo|so)[\s,]+)?(?:do\s+)?(?:(?:you|u)\s+)?(?:want|wanna|(?<=you )need|(?<=u )need)\s+"
    r"(?:(?:some|any|a|an|more|extra|my)\s+)?(?:food|water|drinks?|bread|heals?|healing|health\s?stones?|cookies?"
    r"|portals?|port|fort|fortitude|buffs?|motw|thorns)\b")
_REQUEST_LEAD = re.compile(
    r"^(?:(?:hey|yo|hi|oi|ok|okay|so)[\s,]+)?(?:pl(?:ea)?se?|pls|plz|can|could|would|will|may|mind|got|any"
    r"|need|i\s+need|i\s+could\s+use|i'd\s+(?:like|love)|gimme|give|toss|throw|hook|spare|heal|top|patch"
    r"|conjure|make|how\s+about|some|port|portal|tp|teleport|buff|fort|motw)\b")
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
    cues = (_HEAL, _FOOD, _WATER, _GENERIC_SUPPLY, _HEALTHSTONE, _PORTAL, _BUFF_CUE)
    has_cue = any(cue.search(unquoted) for cue in cues)
    if not has_cue:
        quoted_cue = unquoted != text and any(cue.search(text) for cue in cues)
        return False, 'quoted' if quoted_cue else 'no_action_words'
    if _STATUS.match(text):
        return False, 'status_statement'
    if _OFFER.match(text):
        return False, 'offer_to_bot'
    if '?' not in text and not _REQUEST_LEAD.match(text) and not _POLITE_TAIL.search(text):
        return False, 'not_a_request'
    return True, 'candidate'


_PROMPT = """You classify one chat line a player sent to their game companions (a whisper, party chat or /say).
Decide whether the player is asking a companion, right now, to do one of these:
- heal_requester: heal the player who is speaking (for example "can you top me off?", "heal me pls").
- provide_supplies: hand the speaker conjured food and/or water (for example "got any water?", "can I get food?").
- provide_healthstone: hand the speaker a warlock healthstone (for example "can I get a healthstone?", "cookie pls").
- open_portal: open a mage portal for the speaker (for example "port to Stormwind?", "can I get a portal to Dal?").
- buff_requester: cast a buff on the speaker (for example "Fort me, please", "can I get AI?", "motw pls", "buff me?").
A request counts whether it is aimed at one companion or at the whole group ("anyone got water?",
"can someone heal me?").
Otherwise the intent is none. It is none when the player:
- states what they have or don't need ("I've got water, thanks", "I'm full"),
- offers something to the companion ("want some water?", "you need food?"),
- talks about, quotes or jokes about a request without making one ("he kept asking 'can you top me off?'"),
- asks for something to happen to someone else ("heal the tank"),
- asks a general question ("do mages make food?").
For provide_supplies, supplies is exactly what was asked for: "food", "water", or "both" when both are asked for.
For open_portal, destination is the city named (stormwind, ironforge, darnassus, exodar, theramore, orgrimmar,
undercity, thunder_bluff, silvermoon, stonard, shattrath, dalaran), or none when no city is named.
For buff_requester, buff is the one named: fortitude ("fort"), arcane_intellect ("AI", "int"),
mark_of_the_wild ("motw"), shadow_protection ("shadow prot"), thorns,
or any when the speaker just asks for a buff. Paladin blessings (kings, might, wisdom) are none.
Reply with JSON only: {{"intent": "none|heal_requester|provide_supplies|provide_healthstone|open_portal|buff_requester",
"supplies": "none|food|water|both", "destination": "none|<city>", "buff": "none|any|<buff>"}}

Line: {message}"""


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
    if intent == 'provide_healthstone':
        return ActionIntent(intent, 'none', 'model')
    if intent == 'open_portal':
        destination = str(data.get('destination', 'none') or 'none').strip().lower().replace(' ', '_')
        return ActionIntent(intent, 'none', 'model', destination if destination in DESTINATIONS else 'none')
    if intent == 'buff_requester':
        buff = str(data.get('buff', 'any') or 'any').strip().lower().replace(' ', '_')
        return ActionIntent(intent, 'none', 'model', buff=buff if buff in BUFFS else 'any')
    return ActionIntent(reason='model_none')


def mentioned_buff(text):
    """The one buff the words name, 'any' for a bare "buff me", or None."""
    found = [key for key, pattern in _BUFF_RES.items() if pattern.search(text)]
    if len(found) == 1:
        return found[0]
    if not found and _ANY_BUFF.search(text):
        return 'any'
    return None


def mentioned_destination(text):
    """The one city the words name, or None (no city, or more than one)."""
    found = [key for key, pattern in _DESTINATION_RES.items() if pattern.search(text)]
    return found[0] if len(found) == 1 else None


def reconcile(message, proposed):
    """Keep the model's intent only where the whisper's own words support it."""
    if not proposed.is_action:
        return proposed
    text = _QUOTED.sub(' ', _norm(message))
    if proposed.intent == 'provide_healthstone':
        return proposed if _HEALTHSTONE.search(text) else ActionIntent(reason='healthstone_not_mentioned')
    if proposed.intent == 'buff_requester':
        named = mentioned_buff(text)
        if named is None:
            return ActionIntent(reason='buff_not_mentioned')
        if _BUFF_OTHER.search(text):
            return ActionIntent(reason='buff_for_someone_else')
        # The buff comes from the words; the model can never pick one nobody named.
        return ActionIntent('buff_requester', 'none', 'model', buff=named)
    if proposed.intent == 'open_portal':
        if not _PORTAL.search(text):
            return ActionIntent(reason='portal_not_mentioned')
        # The city comes from the words; the model can never pick one nobody named.
        return ActionIntent('open_portal', 'none', 'model', mentioned_destination(text) or 'none')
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


def queue_action(db, *, event_id, requester_guid, bot_guid, audience, action, config, channel='whisper'):
    """Insert the typed request once per source event. True if this call stored it."""
    if channel not in CHANNELS:
        raise ValueError(channel)
    expiry = max(3, min(60, int(config.get('LLMChatter.Actions.RequestExpirySeconds', 15))))
    with db.cursor() as cursor:
        cursor.execute(
            """INSERT IGNORE INTO llm_chatter_bot_actions
               (event_id, requester_guid, bot_guid, audience, channel, intent, supplies, destination, buff,
                expires_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(6) + INTERVAL %s SECOND)""",
            (event_id, requester_guid, bot_guid, audience.encode('utf-8'), channel, action.intent,
             action.supplies, '' if action.destination == 'none' else action.destination,
             '' if action.buff == 'none' else action.buff, expiry))
        stored = cursor.rowcount == 1
    db.commit()
    return stored


# ---------------------------------------------------------------------------
# Group surfaces (party chat, /say): several bots may hear one request.
# ---------------------------------------------------------------------------
CHANNELS = ('whisper', 'party', 'say')
HEALING_CLASSES = {2, 5, 7, 11}   # paladin, priest, shaman, druid
MAGE_CLASS = 8
WARLOCK_CLASS = 9
PRIEST_CLASS, DRUID_CLASS = 5, 11
BUFF_CLASSES = {'fortitude': (PRIEST_CLASS,), 'shadow_protection': (PRIEST_CLASS,), 'arcane_intellect': (MAGE_CLASS,),
                'mark_of_the_wild': (DRUID_CLASS,), 'thorns': (DRUID_CLASS,)}


def address_of(message, names):
    """(text without a leading "Name," / "@Name", the bot name the line is aimed at or None).

    A name at the start ("Ash, top me off") or anywhere as a whole word ("can you top me
    off Ash?") addresses that bot. Only names in ``names`` count.
    """
    text = (message or '').strip()
    lowered = {name.casefold(): name for name in names if name}
    lead = re.match(r'^@?([\w-]+)\s*[:,]?\s+', text)
    if lead and lead[1].casefold() in lowered:
        return text[lead.end():], lowered[lead[1].casefold()]
    for key, name in lowered.items():
        if re.search(rf'(?<![\w-]){re.escape(key)}(?![\w-])', text.casefold()):
            return text, name
    return text, None


def choose_bot(action, bots, addressed=None):
    """The one bot that should act, or None.

    ``bots``: dicts with bot_guid, bot_name, class (id) and healer (Playerbots heal role),
    in preference order. An addressed bot always gets the request (the worldserver then
    answers "I'm not set up to heal" etc. from its own checks). Unaddressed, a heal goes
    to a bot in the healer role (else a healing class) and supplies to a mage; with none
    in the group nobody acts and the line stays ordinary conversation.
    """
    if addressed:
        return next((b for b in bots if b['bot_name'].casefold() == addressed.casefold()), None)
    if action.intent == 'heal_requester':
        healers = [b for b in bots if b.get('healer')] or [b for b in bots if int(b.get('class') or 0)
                                                           in HEALING_CLASSES]
        return healers[0] if healers else None
    if action.intent in ('provide_supplies', 'open_portal'):
        return next((b for b in bots if int(b.get('class') or 0) == MAGE_CLASS), None)
    if action.intent == 'provide_healthstone':
        return next((b for b in bots if int(b.get('class') or 0) == WARLOCK_CLASS), None)
    if action.intent == 'buff_requester':
        classes = BUFF_CLASSES.get(action.buff, (PRIEST_CLASS, MAGE_CLASS, DRUID_CLASS))
        for wanted in classes:
            bot = next((b for b in bots if int(b.get('class') or 0) == wanted), None)
            if bot:
                return bot
    return None


def admit_turn(db, event_id, turn, audience, bot_guid):
    """Consume this turn once (durable), like whisper/party admission. True if admitted."""
    with db.cursor() as cursor:
        cursor.execute(
            """INSERT IGNORE INTO llm_reactive_reply_turn (turn_key, event_id, audience, bot_guid)
               SELECT %s, id, %s, %s FROM llm_chatter_events
               WHERE id = %s AND status = 'processing' AND expires_at > NOW(6)""",
            (turn, audience.encode('utf-8'), bot_guid, event_id))
        admitted = cursor.rowcount == 1
    db.commit()
    return admitted


def suppress_say_replies(db, requester_guid, event_created_at):
    """A /say line that became an action is answered by the outcome, not by proximity chatter.

    Skips proximity events for the same speaker created around the same line and drops
    their undelivered replies (a reply already being generated can still slip through).
    """
    window = """e.event_type IN ('proximity_player_say', 'proximity_player_conversation')
                AND e.created_at BETWEEN %s - INTERVAL 3 SECOND AND %s + INTERVAL 3 SECOND
                AND JSON_VALID(e.extra_data)
                AND CAST(JSON_UNQUOTE(JSON_EXTRACT(e.extra_data, '$.player_guid')) AS UNSIGNED) = %s"""
    params = (event_created_at, event_created_at, requester_guid)
    with db.cursor() as cursor:
        cursor.execute(f"UPDATE llm_chatter_events e SET e.status = 'skipped' WHERE e.status = 'pending' AND {window}",
                       params)
        cursor.execute(f"""UPDATE llm_chatter_messages m JOIN llm_chatter_events e ON e.id = m.event_id
                           SET m.delivered = 1, m.delivered_at = NOW(), m.drop_reason = 'superseded_by_action'
                           WHERE m.delivered = 0 AND {window}""", params)
    db.commit()


def try_group_action(db, client, config, *, event, channel, message, bots, other_names, audience, turn,
                     reserve=None):
    """Shared party / say path. None = not an action (caller continues as conversation).

    ``reserve`` is the surface's own turn admission (party: reserve_party_reply); /say uses
    admit_turn. The audience stored for /say binds the chosen bot: say:<epoch>:<player>:<bot>.
    """
    if not actions_enabled(config) or not bots:
        return None
    text, addressed = address_of(message, [b['bot_name'] for b in bots])
    if addressed is None:
        lead = re.match(r'^@?([\w-]+)\s*[:,]', (message or '').strip())
        if lead and lead[1].casefold() in {n.casefold() for n in other_names}:
            return None  # spoken to another player
    action = classify(client, config, text)
    event_id = event['id']
    from chatter_trace import record as trace
    trace(event_id=event_id, surface=channel, decision='action_intent', reason=action.reason,
          intent=action.intent, supplies=action.supplies, addressed=bool(addressed))
    if not action.is_action:
        return None
    bot = choose_bot(action, bots, addressed)
    if bot is None:
        trace(event_id=event_id, surface=channel, decision='action_unserved', intent=action.intent)
        return None
    requester = int(event.get('subject_guid') or 0)
    bound = f"{audience}:{bot['bot_guid']}" if channel == 'say' else audience
    from chatter_group_state import _mark_event
    if reserve is not None:
        context = reserve(bot['bot_guid'])
    else:
        from contextlib import nullcontext
        context = nullcontext(admit_turn(db, event_id, turn, audience, bot['bot_guid']))
    with context as admitted:
        if not admitted:
            _mark_event(db, event_id, 'skipped')
            return False
        stored = queue_action(db, event_id=event_id, requester_guid=requester, bot_guid=bot['bot_guid'],
                              audience=bound, action=action, config=config, channel=channel)
    if stored and channel == 'say' and event.get('created_at') is not None:
        suppress_say_replies(db, requester, event['created_at'])
    trace(event_id=event_id, surface=channel, outcome='action_queued' if stored else 'action_duplicate',
          bot_guid=bot['bot_guid'])
    _mark_event(db, event_id, 'completed')
    return stored


_SAY_AUDIENCE = re.compile(r'say:[0-9]+:([0-9]+)')


def process_bot_action_say_event(db, client, config, event):
    """bot_action_say: a grouped real player's /say line with action words (LLMChatterAction.cpp)."""
    from chatter_group_state import _mark_event
    from chatter_shared import parse_extra_data
    extra = parse_extra_data(event.get('extra_data'), event['id'], 'bot_action_say') or {}
    audience = extra.get('reactive_audience', '')
    match = _SAY_AUDIENCE.fullmatch(audience)
    bots = [b for b in extra.get('bots') or [] if isinstance(b, dict) and b.get('bot_guid') and b.get('bot_name')]
    if (not actions_enabled(config) or not match or not extra.get('reactive_turn') or not bots
            or int(match[1]) != int(event.get('subject_guid') or 0) or not extra.get('player_message')):
        _mark_event(db, event['id'], 'skipped')
        return False
    from chatter_group import _is_playerbot_command
    if _is_playerbot_command(extra['player_message']):
        _mark_event(db, event['id'], 'skipped')
        return False
    result = try_group_action(db, client, config, event=event, channel='say', message=extra['player_message'],
                              bots=bots, other_names=(), audience=audience, turn=extra['reactive_turn'])
    if result is None:
        _mark_event(db, event['id'], 'skipped')  # ordinary /say: proximity chatter answers it
        return False
    return result
