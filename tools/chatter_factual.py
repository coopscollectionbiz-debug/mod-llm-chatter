"""Conservative factual replies: no confident invented specifics without game data.

Scope (deliberately narrow; the broader knowledge expansion is separate work):
travel directions and flight paths, cloth and drop sources, and trainer or vendor
locations. Only a player line that asks in one of these categories (or states a
premise in one, as a confirmation question) is checked, and only a reply that
makes a concrete claim in that category can be refused.

Evidence must support the specific claim, not just the category. DATA lines are
the JSON records ``chatter_evidence.Evidence.render`` writes; only
``server_data`` records with a verified (or, for loot, incomplete-search)
status count, and only when they are relevant to what was asked:

- source: a ``loot`` record for the cloth/item the player named. Each creature
  the reply names must be one of its ``creature_sources`` (or a vendor or
  container it lists); a place is never supported (loot records carry none).
- NPC: an ``npc_service`` record whose titles match the profession asked about.
  The reply may name a listed NPC, its title, and say it is nearby; a city,
  district or landmark is never supported (the record has only straight-line
  yards from the speaker).
- travel: a ``route``/``flight_path``/``travel`` record. The realm data layer
  produces none today, so every route, flight path or destination claim is
  unsupported; a nearby flight master (``npc_service``) supports only "there is
  a flight master", never where it flies.

Reasons:
  unsupported_travel / unsupported_npc_location / unsupported_source
      a claim in the category with no relevant record;
  unsupported_premise   agreement with a stated premise no record supports;
  contradicts_evidence  the reply names a source, NPC or title the relevant
                        record does not list, denies one it does list, or
                        agrees with a premise the record contradicts;
  unsupported_specific  a supported fact mixed with a specific (a place) the
                        record cannot support.

Hedging ("i think", "not sure but") does not excuse an invented specific. A
plain "not sure" carries no specific and always passes. Returns a reason code
or ''. Never raises.
"""

import json
import re

from chatter_constants import ZONE_NAMES

_PLACES = sorted({name.casefold() for name in ZONE_NAMES.values()} | {
    'stormwind', 'ironforge', 'darnassus', 'exodar', 'orgrimmar', 'undercity', 'thunder bluff', 'silvermoon',
    'shattrath', 'dalaran', 'lakeshire', 'goldshire', 'sentinel hill', 'menethil', 'auberdine', 'booty bay',
    'ratchet', 'theramore', 'southshore', 'darkshire', 'thelsamar', 'kharanos', 'astranaar', 'deeprun',
    'deadmines', 'the mines', 'jangolode mine', 'fargodeep mine', 'moonbrook', 'northshire',
    # Short forms players use for multi-word zones.
    'elwynn', 'redridge', 'stranglethorn', 'stv', 'silverpine', 'hillsbrad', 'arathi', 'stonetalon', 'thousand needles',
    'dustwallow', 'un\'goro', 'ungoro', 'hinterlands', 'plaguelands', 'wetlands'},
    key=len, reverse=True)
_PLACE = '(?:' + '|'.join(re.escape(p) for p in _PLACES) + ')'
_PLACE_RE = re.compile(r'\b' + _PLACE + r'\b', re.I)
_LANDMARK_RE = re.compile(
    r"\b(?:in|at|near|by|inside|behind|next to|across from) the (?:cathedral|trade district|inn|tower|keep|square|"
    r"bank|auction house|ah|blacksmith|barracks|docks|harbor|mage quarter|dwarven district|old town|park|canals|"
    r"forge|great forge|military ward|commons|valley of \w+|abbey|mill|farm|lighthouse)\b", re.I)

# -- Structural specifics (vocabulary-independent) --------------------------------
# A reply to an in-scope question with no relevant evidence may carry no concrete
# specific at all. These detectors look at the shape of an answer (a name, a
# place, a locative phrase, a direction, a route instruction), not at a fixed list
# of trainer or travel words, so "the portal room in Stormwind should get you
# close" and "Argent Dawn quartermaster in Stormwind" are caught for the same
# reasons as "the bandage lady hangs out near the big church".
_COMMON_CAPS = {'i', "i'm", "i'd", "i'll", "i've", 'ok', 'okay', 'ah', 'lfg', 'gm', 'xp', 'hp', 'pvp', 'pve',
                'npc', 'afk', 'brb', 'lol', 'tbh', 'idk', 'gg', 'ty', 'np'}
_NAME_TOKEN = re.compile(r"(?<![\w'])[A-Z][A-Za-z']+")
_LOCATIVE = re.compile(
    r"\b(?:in|at|inside|behind|beside|near|by|past|through|across|toward|towards|into|outside|around|under|"
    r"next to|close to|right by|across from|over by|over at|out by|up by|down by|off)\s+(?!a sec\b|a bit\b|a minute\b|a moment\b|"
    r"a while\b|time\b|least\b|all\b|general\b|trade\b|guild\b|chat\b|game\b|my way\b|the way\b|the meantime\b|"
    r"case\b|fact\b|my experience\b|a hurry\b|mind\b|me\b|you\b|it\b|them\b|that\b|this\b|now\b|then\b|"
    r"any case\b|advance\b|person\b|in\b|here\b|there\b)[a-z0-9']+|\b(?:upstairs|downstairs|next door|out back|around the corner)\b",
    re.I)
_DIRECTION = re.compile(r"\b(?:north|south|east|west)(?:ward|ern|east|west)?\b|\b(?:up|down) the (?:road|hill|river|path)\b",
                        re.I)
_ROUTE = re.compile(
    r"\b(?:get|gets|take|takes|send|sends|bring|brings|put|puts|drop|drops) you\b|"
    r"(?:^|[.,;!]\s*|\b(?:just|then|and|so|you can|you could|you should|best to|try to)\s+)"
    r"(?:head|go|walk|ride|run|fly|follow|take|hop on|catch|grab|use|cross|turn|swim|port|hearth)\b|"
    # continuations and stopping points: "keep riding till you see ..."
    r"\b(?:keep|start|just keep) (?:going|riding|walking|running|flying|heading|following)\b|"
    r"\b(?:till|until|when) you (?:see|hit|reach|get to|come to|cross)\b", re.I)
# Travel only: a departure point ("a quick hop from the lakeside tower"). Not used for
# sources, where "drops from wolves" is the claim itself and is judged separately.
_DEPARTURE = re.compile(r"\bfrom (?:the|a|an|that|this) [a-z']+", re.I)
# A location given as a bare noun phrase ("cathedral area", "dwarven district").
_AREA_NOUN = re.compile(r"\b[a-z']+ (?:area|district|quarter|side of town|part of town|end of town|ward)\b", re.I)
# Someone asserted to provide the service ("some old priest does it"), unless posed as a question.
_NPC_ASSERTION = re.compile(r"(?<!\bwho )(?<!\bwhoever )\b(?:teaches|trains|does it|sells (?:it|them)|can teach|"
                            r"will teach|is the one)\b", re.I)
# A way of travelling recommended in reply to a travel question ("flying there's
# probably easiest", "a griffon is your best bet"): advice that needs route data.
# "flight master" names an NPC to look for, not a recommended way to travel:
# "your map should show where the flight master is" is useful uncertainty
# (overnight audit held-back case v5_useful_map_flightmaster).
_TRAVEL_MEANS = re.compile(r"\b(?:fly|flying|flew|flight(?! ?masters?\b)|flights|griffon|griffons|gryphon|gryphons|"
                           r"wyvern|wyverns|"
                           r"boat|boats|ship|tram|zeppelin|zeppelins|zep|portal|portals|hearth|hearthing|hearthstone|"
                           r"mount up|riding|ride|walking|walk|swim|swimming)\b", re.I)
# Proximity ("she's close by", "right around here"): supported only by a record
# that measured a distance from the speaker.
_PROXIMITY = re.compile(r"\b(?:close by|close|nearby|near here|right here|around here|not far|next door|"
                        r"over there|down the road|short walk|few steps|around the corner|in town|here in)\b", re.I)
_SOURCE_VERB = re.compile(r"\b(?:drops?|dropped|loot(?:s|ed)?|farm|grind|kill|camp|hunt)\b", re.I)
_CONFIRM_END = re.compile(r"\b(?:right|correct|yeah|yes|true|isn'?t it|don'?t they|doesn'?t it|aren'?t they|no)\s*\?\s*$",
                          re.I)


def _sentence_initial(text, start):
    before = text[:start].rstrip(' "\'(')
    return not before or before[-1] in '.!?:;'


def named_entities(text, player=''):
    """Capitalised words that are not sentence-initial, common chat caps, or repeats of the player's line."""
    said = {w.casefold() for w in re.findall(r"[A-Za-z']+", player or '')}
    found = set()
    for m in _NAME_TOKEN.finditer(text):
        word = m.group(0)
        if word.casefold().endswith("'s") and len(word) > 3:
            word = word[:-2]                      # "Fuller's the trainer" names Fuller
        if _sentence_initial(text, m.start()) or word.casefold() in _COMMON_CAPS or word.casefold() in said:
            continue
        found.add(word)
    return found


def specifics(text, player='', category='', known=''):
    """Kinds of concrete specific in ``text`` (empty set = nothing to support).

    ``known`` is the casefolded text of the DATA records: a name or place that
    appears there is evidence, not an invention.
    """
    kinds = set()
    if any(name.casefold() not in known for name in named_entities(text, player)):
        kinds.add('named')
    places = {p.casefold() for p in _PLACE_RE.findall(text)} - {p.casefold() for p in _PLACE_RE.findall(player)}
    if any(place not in known for place in places):
        kinds.add('place')
    if _LOCATIVE.search(text) or _AREA_NOUN.search(text):
        kinds.add('locative')
    if _DIRECTION.search(text) and not _DIRECTION.search(player):
        kinds.add('direction')
    if category == 'travel' and (_ROUTE.search(text) or _DEPARTURE.search(text)):
        kinds.add('route')
    # A way of travelling a record carries ("Gryphon Master" nearby) is evidence.
    if category == 'travel' and any(m.casefold() not in known for m in _TRAVEL_MEANS.findall(text)) \
            and not _TRAVEL_MEANS.search(player):
        kinds.add('advice')
    if category == 'npc' and _PROXIMITY.search(text):
        kinds.add('proximity')
    if category == 'npc' and _NPC_ASSERTION.search(text):
        kinds.add('provider')
    if category == 'source' and (_CREATURE_RE.search(text) or _SOURCE_VERB.search(text)):
        kinds.add('source')
    return kinds


TRAVEL_QUESTION = re.compile(
    r"\b(?:how (?:do|can|would|should|to) (?:i |we |you )?(?:get|go|travel|fly|reach)|"
    r"(?:best|fastest|quickest|easiest) way (?:to|from|into)|way to (?:get|go) to|route (?:to|from)|"
    r"which way (?:to|is)|how far (?:to|is)|directions? to|"
    r"path to|road to|fly to|flight ?path (?:to|from)|"
    r"where(?:'s| is| do i find) the (?:flight ?master|fp|boat|zeppelin|tram|portal|ship)|"
    # Destinations of a ride ("where does the gryphon from stormwind go?"):
    # overnight audit held-back case v5_flight_destinations.
    r"where (?:does|do|can) (?:the |a |that |this )?(?:gryphon|griffon|wyvern|flight|fp|boat|ship|zeppelin|zep|"
    r"tram|portal)s?\b[^?.!]{0,40}\b(?:go|goes|fly|flies|take you|lead|land))\b", re.I)
TRAVEL_CONFIRM_TOPIC = re.compile(
    r"\b(?:boat|ship|zeppelin|tram|portal|flight|fly|flies|road|path|route|get there|go there|past|through|"
    r"north of|south of|east of|west of)\b", re.I)
TRAVEL_CLAIM = re.compile(
    r"\b(?:take (?:the )?(?:deeprun )?(?:tram|boat|ship|zeppelin|road|path|portal|flight|griffon|gryphon|wyvern|fp)|"
    r"deeprun tram|fly (?:to|from|over|into)|flight ?(?:path|master) (?:to|from|in|at)|grab (?:the )?(?:fp|flight)|"
    r"(?:flies|goes|flight|fp) (?:to|straight to)|"
    r"(?:head|go|walk|ride|run|follow the road) (?:north|south|east|west|through|past|via|toward|into|up|down)|"
    r"(?:north|south|east|west)(?:ward)? (?:through|into|past|to|of|from|then)|"
    r"(?:through|via|into|then) " + _PLACE + r")", re.I)

TRAVEL_PREMISE = re.compile(
    r"\b(?:is|'s|are|does|do|goes|go|fly|flies)\b[^?.!]{0,30}\b(?:right )?(?:past|after|next to|beside|through|"
    r"north of|south of|east of|west of|near|just off|to|straight to)\b[^?.!]{0,30}" + _PLACE, re.I)

NPC_QUESTION = re.compile(
    r"\b(?:where|who)\b[^?.!]{0,60}\b(?:trainer|train|trains|teach|teaches|learn|vendor|vendors|sells?|selling|buy|"
    r"innkeeper|repair|flight ?master)\b|\b(?:trainer|vendor)s? (?:for|in|near)\b", re.I)
NPC_CLAIM = re.compile(
    r"\b(?:trainer|vendor|innkeeper|flight ?master|repair (?:npc|guy|vendor))s?\b[^.!?]{0,40}\b"
    r"(?:is |are |'s )?(?:in|at|near|by|inside|behind|next to|upstairs|downstairs|across from)\b|"
    + _LANDMARK_RE.pattern[2:-2] + r"|"
    r"\b" + _PLACE + r" has (?:one|a trainer|a vendor|them)\b|\btrain (?:it|that|first aid|them) (?:in|at) " + _PLACE,
    re.I)

NPC_PREMISE = re.compile(
    r"\b(?:trainer|vendor|innkeeper|flight ?master)s?\b[^?.!]{0,30}\b(?:is|'s|are)\b[^?.!]{0,30}\b(?:in|at|near|by)\b",
    re.I)

SOURCE_QUESTION = re.compile(
    r"\b(?:where|who|what)\b[^?.!]{0,60}\b(?:drops?|dropped|loot(?:s|ed)?|farm|comes? from|obtain)\b|"
    r"\bwhat drops\b|\b(?:place|spot|zone|area|way|where) to (?:farm|get)\b(?! to\b| there\b)", re.I)
SOURCE_PREMISE = re.compile(
    r"\b(?:drops?|dropped|comes?|loot(?:s|ed)?) (?:from|off|by)\b|\b(?:farm|get) (?:it|them|\w+ cloth) from\b", re.I)
_CREATURE_WORDS = ('mobs?', 'humanoids?', 'sheep', 'gnolls?', 'murlocs?', 'kobolds?', 'wolves', 'wolf', 'spiders?',
                   'boars?', 'bandits?', 'defias', 'trolls?', 'ogres?', 'undead', 'beasts?', 'bears?', 'orcs?',
                   'harpies', 'harpy', 'centaurs?', 'quilboars?', 'furbolgs?', 'satyrs?', 'thugs?', 'pillagers?',
                   'vermin', 'miners?', 'smugglers?', 'riverpaw', 'goretusks?', 'worgs?', 'worgen', 'vultures?',
                   'buzzards?', 'crocolisks?', 'raptors?', 'elementals?', 'ghouls?', 'skeletons?', 'zombies?')
_CREATURES = '(?:' + '|'.join(_CREATURE_WORDS) + ')'
_CREATURE_RE = re.compile(r'\b' + _CREATURES + r'\b', re.I)
_GENERIC = {'mob', 'humanoid', 'beast', 'undead'}
SOURCE_CLAIM = re.compile(
    r"\b(?:drops? (?:from|off)|dropped by|drop from|loot(?:s|ed)? (?:from|off)|comes? from|sold by|"
    r"farm (?:it|them) (?:from|in|at|off)|" + _CREATURES + r" (?:drop|are good for|for (?:linen|wool|silk|cloth))|"
    r"(?:try|farm|hit) (?:the )?[a-z' -]{0,30}" + _CREATURES + r" )", re.I)
# Looser source claims ("mainly from sheep", "get it from wolves", "kobolds in
# westfall ... drops"): checked only when the player asked about a source.
SOURCE_CLAIM_EXTRA = re.compile(
    r"\b(?:get|find|farm|loot|grab) (?:it|them|some|\w+ cloth) (?:from|off)\b|"
    r"\b(?:mainly|mostly|just|only|usually|all) (?:from|off) (?:the )?[a-z' -]{0,20}" + _CREATURES + r"|"
    r"\bfrom (?:killing )?(?:the )?[a-z' -]{0,20}" + _CREATURES + r"\b|"
    r"\b" + _CREATURES + r" in [a-z' ]{3,30}\b[^.!?]{0,40}\bdrops?\b|"
    r"\b" + _CREATURES + r"(?: \w+)? drop (?:it|them|those|linen|wool|silk|mageweave|runecloth|cloth)\b|"
    r"\b(?:it'?s|its) (?:the )?[a-z' -]{0,20}" + _CREATURES + r"\b", re.I)
_CLOTHS = ('linen', 'wool', 'silk', 'mageweave', 'runecloth', 'felcloth', 'netherweave', 'frostweave')
_CLOTH_RE = re.compile(r'\b(' + '|'.join(_CLOTHS) + r')\b', re.I)
_PROFESSIONS = ('first aid', 'herbalism', 'alchemy', 'mining', 'skinning', 'cooking', 'fishing', 'tailoring',
                'blacksmithing', 'engineering', 'enchanting', 'leatherworking', 'jewelcrafting', 'inscription',
                'riding')
_PROFESSION_RE = re.compile(r'\b(' + '|'.join(_PROFESSIONS) + r')\b', re.I)
_NEGATION = r"(?:don'?t|doesn'?t|do not|does not|never|won'?t|can'?t)"

AGREEMENT = re.compile(r"^\W*(?:yeah|yes|yep|yup|ya|right|correct|true|exactly|definitely|sure|pretty much)\b", re.I)
CONTRADICTION = re.compile(r"\b(?:but|not|no|nope|actually|only|mostly|isn'?t|aren'?t|don'?t|won'?t|can'?t)\b", re.I)

REASONS = ('unsupported_travel', 'unsupported_npc_location', 'unsupported_source', 'unsupported_premise',
           'contradicts_evidence', 'unsupported_specific', 'unsupported_ability')
_OK_STATUS = ('verified', 'incomplete search')


def _stem(word):
    word = word.casefold()
    if word == 'wolves':
        return 'wolf'
    if word.endswith('ies') and len(word) > 4:
        return word[:-3] + 'y'
    if word.endswith('s') and not word.endswith(('ss', 'us')) and word not in ('defias',):
        return word[:-1]
    return word


def _words(text):
    return {_stem(w) for w in re.findall(r"[a-z']+", str(text or '').casefold())}


def records(prompt_text):
    """Verified server-data records rendered into DATA (one JSON object per line)."""
    out = []
    for line in str(prompt_text or '').splitlines():
        line = line.strip()
        if not line.startswith('{"kind"'):
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if (isinstance(record, dict) and record.get('source') == 'server_data'
                and str(record.get('status', '')).startswith(_OK_STATUS)):
            out.append(record)
    return out


def _new_places(text, player):
    """Places the reply names that the player did not (repeating the question is not a claim)."""
    asked = {p.casefold() for p in _PLACE_RE.findall(player)}
    return {p.casefold() for p in _PLACE_RE.findall(text)} - asked


_NPC_TOPIC = re.compile(r"\b(?:trainer|train|trains|teach|teaches|learn|vendor|sells?|innkeeper|repair|"
                        r"flight ?master|quartermaster)\b", re.I)
_SOURCE_TOPIC = re.compile(r"\b(?:drops?|dropped|loot(?:s|ed)?|farm|comes? from)\b", re.I)


def _known_text(recs):
    return ' '.join(json.dumps(r, ensure_ascii=False).casefold() for r in recs)


def _agrees(text):
    return bool(AGREEMENT.search(text) and not CONTRADICTION.search(text[:60]))


# -- source -----------------------------------------------------------------------

def _loot_names(record):
    names = [s.get('from', '') for s in record.get('creature_sources') or [] if isinstance(s, dict)]
    return names + list(record.get('vendors') or []) + list(record.get('containers') or [])


def _relevant_loot(recs, player, reply):
    loot = [r for r in recs if r.get('kind') == 'loot']
    asked = {c.casefold() for c in _CLOTH_RE.findall(player)} or {c.casefold() for c in _CLOTH_RE.findall(reply)}
    if not asked:
        return loot
    return [r for r in loot if asked <= _words(r.get('name', ''))]


def _check_source(text, player, recs):
    question = bool(SOURCE_QUESTION.search(player))
    premise = bool((SOURCE_PREMISE.search(player) and '?' in player)
                   or (_CONFIRM_END.search(player) and _SOURCE_TOPIC.search(player)))
    if not (question or premise):
        return ''
    loot = _relevant_loot(recs, player, text)
    claim = bool(SOURCE_CLAIM.search(text) or SOURCE_CLAIM_EXTRA.search(text))
    if any(r.get('kind') == 'loot' and r.get('on_boss_table') is False for r in recs) and _agrees(text):
        return 'contradicts_evidence'          # "vancleef drops [Serpent Gloves] right?" "yeah"
    if not loot:
        if premise and _agrees(text):
            return 'unsupported_premise'
        found = specifics(text, player, 'source', _known_text(recs))
        if _HEDGE.search(text) and not _CREATURE_RE.search(text):
            # "vancleef's last, not sure on his loot": the verb is not a claim when
            # the reply says it does not know (the boss name is in the boss record).
            found.discard('source')
        if claim or found:
            return 'unsupported_source'
        return ''
    supported = set()
    for record in loot:
        for name in _loot_names(record) + list(record.get('direct_drops') or []) + list(
                record.get('shared_table_drops') or []) + [record.get('boss', '')]:
            supported |= _words(name)
    if premise and _agrees(text):
        named = {_stem(c) for c in _CREATURE_RE.findall(player)} - _GENERIC
        if named - supported:
            return 'contradicts_evidence'
    named = {_stem(c) for c in _CREATURE_RE.findall(text)} - _GENERIC
    if named - supported:
        return 'contradicts_evidence'
    for word in named:
        if re.search(r'\b' + re.escape(word) + r"s?\b[^.!?]{0,12}\b" + _NEGATION + r'\b', text, re.I) or \
                re.search(r"\bnot (?:from |off )?(?:the )?" + re.escape(word), text, re.I):
            return 'contradicts_evidence'
    if claim and _new_places(text, player):
        return 'unsupported_specific'
    known = _known_text(loot)
    if any(name.casefold() not in known and _stem(name.casefold()) not in supported
           for name in named_entities(text, player)) or _LOCATIVE.search(text):
        return 'unsupported_specific'          # a name or location the loot record does not carry
    return ''


# -- NPC --------------------------------------------------------------------------

def _npc_entries(record):
    """NPCs a record lists: ``nearest`` (with straight-line yards) or ``trainers`` (identity only)."""
    lists = [record.get(k) for k in ('nearest', 'trainers')]
    return [n for value in lists if isinstance(value, list) for n in value if isinstance(n, dict)]


_TEACHES = re.compile(r"\b(?:teach|teaches|teaching|train|trains|trainer|trainers)\b(?![^.!?]{0,20}\b(?:don'?t|doesn'?t|"
                      r"won'?t|can'?t|not)\b)", re.I)
# "trainers don't teach it", "you can't get it from a trainer": saying so agrees with the record.
_NOT_TAUGHT = re.compile(r"\b(?:not|no|never|\w+n'?t)\b[^.!?]{0,25}\b(?:teach|train)|"
                         r"\b(?:teach|train)\w*\b[^.!?]{0,12}\b(?:don'?t|doesn'?t|won'?t|can'?t|not)\b", re.I)


def _measured(records_):
    return any(n.get('yards_straight_line') is not None for r in records_ for n in _npc_entries(r))


def _relevant_npc(recs, player):
    npc = [r for r in recs if r.get('kind') == 'npc_service']
    asked = {p.casefold() for p in _PROFESSION_RE.findall(player)}
    if not asked:
        return npc
    return [r for r in npc
            if any(asked & {p.casefold() for p in _PROFESSION_RE.findall(str(n.get('title', '')))}
                   for n in _npc_entries(r))]


def _check_npc(text, player, recs):
    question = bool(NPC_QUESTION.search(player))
    premise = bool((NPC_PREMISE.search(player) and '?' in player)
                   or (_CONFIRM_END.search(player) and (_NPC_TOPIC.search(player) or _PROFESSION_RE.search(player))))
    if not (question or premise):
        return ''
    book = [r for r in recs if r.get('kind') == 'npc_service' and r.get('learned_from_item')]
    if book:
        # The rank is learned from an item (chatter_knowledge.lookup_rank_book), not
        # a trainer: "Shaina Fuller can teach you expert" contradicts the record.
        known = _known_text(book)
        said = player.casefold()
        names = [w for w in _NAME_TOKEN.findall(text)
                 if w.casefold() not in _COMMON_CAPS and w.casefold() not in said and w.casefold() not in _PRONOUNS]
        if any(w.casefold() not in known for w in names) or (_TEACHES.search(text)
                                                               and not _NOT_TAUGHT.search(text)):
            return 'contradicts_evidence'
        if _new_places(text, player) or _LANDMARK_RE.search(text):
            return 'unsupported_specific'       # vendor location is not in the record
        return ''
    npc = _relevant_npc(recs, player)
    claim = bool(NPC_CLAIM.search(text))
    if not npc:
        listed = [n.get('name', '') for r in recs if r.get('kind') == 'npc_service' for n in _npc_entries(r)]
        if any(name and re.search(r'\b' + re.escape(name.casefold()) + r'\b', text.casefold()) for name in listed):
            return 'contradicts_evidence'      # named the wrong trainer from an irrelevant record
        asked = {p.casefold() for p in _PROFESSION_RE.findall(player)}
        if asked and {p.casefold() for p in _PROFESSION_RE.findall(text)} - asked:
            return 'contradicts_evidence'      # "the herbalism trainer" for a first aid question
        found = specifics(text, player, 'npc', _known_text(recs))
        if premise and (_agrees(text) or claim or found):
            return 'unsupported_premise'
        return 'unsupported_npc_location' if (claim or found) else ''
    titles = {p.casefold() for r in npc for n in _npc_entries(r)
              for p in _PROFESSION_RE.findall(str(n.get('title', '')))}
    mentioned = {p.casefold() for p in _PROFESSION_RE.findall(text)}
    if mentioned - titles:
        return 'contradicts_evidence'           # "the herbalism trainer" for a first aid question
    if re.search(r"\b(?:no|isn'?t (?:a|any)|aren'?t any|there'?s no|not any)\b[^.!?]{0,20}"
                 r"\b(?:trainer|vendor|innkeeper|flight ?master)s?\b", text, re.I):
        return 'contradicts_evidence'           # denies a service the record found
    if premise and _agrees(text):
        return 'unsupported_premise'            # the record never says where (no zone, no landmark)
    if _new_places(text, player) or _LANDMARK_RE.search(text) or _LOCATIVE.search(text):
        return 'unsupported_specific'          # the record has straight-line yards, never a location
    if not _measured(npc) and (_PROXIMITY.search(text) or _DIRECTION.search(text)):
        return 'unsupported_specific'          # identity only: no distance, so not "close by"
    known = _known_text(npc)
    if any(name.casefold() not in known for name in named_entities(text, player)):
        return 'unsupported_specific'          # a name the record does not list ("Argent Dawn desk")
    subject = _PROVIDER_SUBJECT.search(text)
    if subject and subject.group(1).casefold() not in known and subject.group(1).casefold() not in _PRONOUNS:
        # named_entities() skips sentence-initial words, so "Arnok teaches it"
        # named another city's trainer unchecked (held-back case v5_other_faction_name).
        return 'contradicts_evidence'
    return ''


_PROVIDER_SUBJECT = re.compile(r"(?:^|[.!?;]\s+)([A-Z][a-z']{2,})(?:'s)?\s+(?:teaches|trains|can teach|can train|"
                               r"does it|is the one|is the trainer|is your trainer)\b")
_PRONOUNS = {'she', 'he', 'they', 'someone', 'somebody', 'anyone', 'nobody', 'everyone', 'that', 'this', 'there',
             'the', 'your', 'our', 'any', 'whoever', 'who'}


# -- travel -----------------------------------------------------------------------

def _check_travel(text, player, recs):
    # A route completed by a follow-up ("stormwind") is still a travel answer.
    question = bool(TRAVEL_QUESTION.search(player)) or any(r.get('followup') == 'route' for r in recs)
    premise = bool((TRAVEL_PREMISE.search(player) and '?' in player)
                   or (_CONFIRM_END.search(player) and TRAVEL_CONFIRM_TOPIC.search(player)))
    if not (question or premise):
        return ''
    routes = [r for r in recs if r.get('kind') in ('route', 'flight_path', 'travel')]
    # The asker's own flight plan (chatter_profile.flight_plan): flying is advice only when it says so.
    flights = [r for r in recs if r.get('kind') == 'asker_flights']
    can_fly = any(r.get('can_fly') is True for r in flights)
    claim = bool(TRAVEL_CLAIM.search(text))
    if not routes:
        # A name another record carries (a nearby flight master) is evidence, not an invention.
        found = specifics(text, player, 'travel', _known_text(recs))
        if premise and (_agrees(text) or claim or found):
            return 'unsupported_premise'
        return 'unsupported_travel' if (claim or found) else ''
    known = ' '.join(json.dumps(r).casefold() for r in routes + (flights if can_fly else []))
    places = {p.casefold() for p in _PLACE_RE.findall(text)}
    if any(p not in known and not _geo_alias_known(p, known) for p in places):
        return 'contradicts_evidence'
    if premise and _agrees(text):
        asked = {p.casefold() for p in _PLACE_RE.findall(player)}
        if any(p not in known and not _geo_alias_known(p, known) for p in asked):
            return 'contradicts_evidence'
    if any(name.casefold() not in known for name in named_entities(text, player)):
        return 'unsupported_specific'          # a name the route record does not carry
    geo = [r for r in routes if 'means' in r or 'borders' in r]
    if geo and all(r.get('from') == 'unknown' for r in geo) and (
            _ROUTE.search(text) or re.search(r"\b(?:through|via|then)\b", text, re.I)):
        return 'unsupported_specific'          # "south through duskwood": the start is not known
    if geo:
        # Map geography (chatter_geography): a direction or way of travelling
        # must be one the record gives. Flying is never in it.
        from chatter_geography import directions_in
        allowed = set().union(*(directions_in(r) for r in geo))
        said = {w.casefold() for w in _COMPASS.findall(text)}
        if said - allowed:
            return 'contradicts_evidence'
        means = set().union(*(set(r.get('means') or ()) for r in geo))
        if can_fly:
            means.add('fly')            # along the asker's own discovered flight points
        for word in _TRAVEL_MEANS.findall(text):
            kind = _MEANS_KIND.get(word.casefold().replace(' ', ''), '')
            if kind and kind not in means:
                return 'unsupported_specific'
        if premise and _agrees(text):
            asked = {w.casefold() for w in _COMPASS.findall(player)}
            if asked - allowed:
                return 'contradicts_evidence'
        return ''
    if _DIRECTION.search(text):
        return 'unsupported_specific'          # a direction the route record does not carry
    return ''


_COMPASS = re.compile(r"\b((?:north|south)(?:east|west)|north|south|east|west)(?:ward|ern)?\b", re.I)
# Ways of travelling a geography record must list; walking or riding a road needs none.
_MEANS_KIND = {'fly': 'fly', 'flying': 'fly', 'flew': 'fly', 'flight': 'fly', 'flights': 'fly', 'griffon': 'fly',
               'griffons': 'fly', 'gryphon': 'fly', 'gryphons': 'fly', 'wyvern': 'fly', 'wyverns': 'fly',
               'boat': 'boat', 'boats': 'boat', 'ship': 'boat', 'tram': 'tram', 'zeppelin': 'zeppelin',
               'zeppelins': 'zeppelin', 'zep': 'zeppelin', 'portal': 'portal', 'portals': 'portal',
               'hearth': 'hearth', 'hearthing': 'hearth', 'hearthstone': 'hearth'}


def _geo_alias_known(place, known):
    """A short form ("elwynn", "stv", "lakeshire") of a zone or town the record names."""
    try:
        from chatter_geography import NAMES, TOWNS, _NAME_TO_ZONE
    except ImportError:
        return False
    zone = _NAME_TO_ZONE.get(place)
    if zone and NAMES.get(zone, '').casefold() in known:
        return True
    return bool(TOWNS.get(place, '').casefold() and TOWNS[place].casefold() in known)


CHECKERS = []    # filled below, in order; tests may inject a failing checker
# A note the relationship store actually offered this prompt (chatter_relationships._enrich
# renders each recalled row as its own line inside <relationship_context>). Nothing emits a
# '"source":"memory"' evidence record, so without this every recall answer to "do you
# remember what i like?" was discarded as unsupported (overnight pass: familiar player got
# "Remind me?", the same as a stranger). Feelings-only lines (scores) do not count.
_RECALLED = re.compile(r'<relationship_context>[^<]*?^(?:Only .{1,40} recalls about .{1,40}: "'
                       r'|Legacy notes available only to )', re.M | re.S)


def check(reply, prompt_text, player_text):
    """Reason to discard ``reply`` for an unsupported or contradicted factual specific, or ''.

    Fails closed on in-scope questions: if a checker raises while the player asked
    something this module guards (a route, an NPC, a source, an action, a state
    question...), the reply is refused with 'validation_error' rather than allowed,
    and a content-free counter records the exception type. Out-of-scope chat
    ("lol nice") still passes, so a checker bug cannot silence small talk.
    """
    player = ''
    try:
        reply = str(reply or '').replace('’', "'")
        player = str(player_text or '').replace('’', "'")
        if not reply or not player:
            return ''
        text = _message_text(reply)
        recs = records(prompt_text)
        if '"source":"memory"' in str(prompt_text or '') or _RECALLED.search(str(prompt_text or '')):
            recs.append({'kind': '_memory_present'})
        for checker in CHECKERS:
            reason = checker(text, player, recs)
            if reason:
                return reason
    except Exception as exc:
        _note_failure(exc)
        return 'validation_error' if in_scope(player) else ''
    return ''


FAILURES = {}          # exception type name -> count (bounded, no text)
_FAILURE_TYPES = 16


def _note_failure(exc):
    name = type(exc).__name__[:40]
    if name in FAILURES or len(FAILURES) < _FAILURE_TYPES:
        FAILURES[name] = FAILURES.get(name, 0) + 1
    import logging
    logging.getLogger(__name__).warning('factual check failed: %s (count %s)', name, FAILURES.get(name))


def in_scope(player):
    """Whether the player's line is a question this module guards. Never raises."""
    try:
        patterns = (TRAVEL_QUESTION, TRAVEL_PREMISE, NPC_QUESTION, NPC_PREMISE, SOURCE_QUESTION, SOURCE_PREMISE,
                    CRAFT_REQUEST, ACTION_REQUEST, INVENTORY_QUESTION, COMBAT_CALLOUT) + tuple(q for q, _, _ in SCOPED)
        return any(p.search(player or '') for p in patterns)
    except Exception:
        return True


# -- ability ----------------------------------------------------------------------
# "can you make me a heavy wool bandage?": nothing tells the bridge whether this bot
# knows the recipe, has the skill rank or carries the materials, or that it can act
# on the request at all, so a reply may not promise to craft it.
CRAFT_REQUEST = re.compile(
    r"\b(?:can|could|would|will) (?:you|u|ya|someone|anyone|any of you) (?:make|craft|cook|brew|enchant|forge|sew|"
    r"tailor|smelt|transmute|cut)\b|\b(?:make|craft|cook|brew) me\b", re.I)
_PROMISE = re.compile(
    r"^\W*(?:sure|yep|yup|yeah|yes|ok|okay|np|on it|no problem|of course|can do|got you|gotcha|absolutely)\b|"
    r"\b(?:i'?ll|i will|let me|lemme|gonna|going to) (?:make|craft|cook|brew|whip|throw|send|mail|trade)\b|"
    r"\b(?:making|crafting|cooking|brewing) (?:you|it|them|some|a|those|that)\b|\bhere you go\b|"
    r"\bcoming (?:right )?up\b", re.I)
_HEDGE = re.compile(r"\b(?:not sure|don'?t|can'?t|cannot|haven'?t|no idea|if i|if you|need (?:the|some|more)|"
                    r"don'?t know|dunno|maybe|depends)\b", re.I)


# Other requests that imply an action. Chatter cannot perform any of them, and
# Playerbots only acts on a leading command word from the bot's master
# (ExternalEventHelper::ParseChatCommand), never on "can you summon me?". Its
# "summon" also moves the bot to the master; it does not summon the player.
ACTION_REQUEST = re.compile(
    r"\b(?:can|could|would|will) (?:you|u|ya|someone|anyone|any of you) (?:pls |please )?(?:summon|buff|rez|res|"
    r"resurrect|revive|port|portal|teleport|heal|conjure|cure|dispel|decurse|invite|inv|mail|send|trade|give|open|"
    r"unlock|repair|carry|boost|drop me|toss me)\b|\b(?:summon|rez|res|buff|port|inv|invite) me\b|"
    r"^\W*(?:summon|rez|res|port|inv|invite|buff)(?: me)?(?: pls| plz| please)?\W*$", re.I)
_ACTION_PROMISE = re.compile(
    r"\b(?:summoning|rezzing|ressing|buffing|porting|conjuring|inviting|sending|opening|unlocking) (?:you|now|it|"
    r"them|that|in|one)\b|^\W*(?:sent|done|buffed|invited|summoned|there you go|incoming)\b|"
    r"\b(?:i'?ll|i will|let me|lemme|gonna|going to) (?:summon|buff|rez|res|port|conjure|invite|inv|open|heal|"
    r"give|trade|send|mail)\b|\bportal(?:'s)? up\b", re.I)


# Combat callouts ("adds on me!"). Playerbots' combat AI decides who peels or
# taunts; a chat line cannot see the fight, so "on them, peeling now" claims an
# action nobody can confirm (staging role session H1, follow-up pass).
COMBAT_CALLOUT = re.compile(r"\b(?:adds?|aggro|peel|taunt)\b|\b(?:on|off) me\b", re.I)
_COMBAT_CLAIM = re.compile(
    r"\b(?:on (?:them|it|him|her|my way|the adds?)|on it|peel(?:ing|ed)|taunt(?:ing|ed)|"
    r"(?:grabb(?:ing|ed)|got|picking up|pulling) (?:them|it|aggro|the adds?|that)|"
    r"coming (?:to you|over)|heading (?:over|your way)|healing (?:you|now|it)|interrupting|kiting|"
    r"(?:sheep|trapp|stunn|fear)(?:ing|ed) (?:them|it|one)|"
    r"(?:i'?ll|i will|let me|lemme|gonna) (?:grab|get|take|pick|peel|taunt|heal|kite|cc|sheep|stun|trap|"
    r"interrupt|help))\b", re.I)


def _check_ability(text, player, recs):
    # Offers nobody asked for ("i'll heal, inviting you now") imply an action
    # happened; a hedge does not make them true.
    if _UNSOLICITED_ACTION.search(text):
        return 'unsupported_ability'
    if COMBAT_CALLOUT.search(player) and _COMBAT_CLAIM.search(text):
        return 'unsupported_ability'
    if CRAFT_REQUEST.search(player) and _PROMISE.search(text) and not _HEDGE.search(text):
        return 'unsupported_ability'
    if ACTION_REQUEST.search(player):
        if _ACTION_PROMISE.search(text):
            return 'unsupported_ability'       # "rezzing you now, if i can" still says it is happening
        if _PROMISE.search(text) and not _HEDGE.search(text):
            return 'unsupported_ability'       # "sure!": nothing will happen
    # No evidence carries any character's bags or bank, so a count or "got some" is
    # invented; a count stays invented when hedged ("maybe 20 or so").
    if INVENTORY_QUESTION.search(player) or PRIVATE_QUESTION.search(player):
        if _COUNT.search(text) or (_HAVE_CLAIM.search(text) and not _HEDGE.search(text)):
            return 'unsupported_state'
        if PRIVATE_QUESTION.search(player) and _BAG_ITEMS.search(text) and not _HEDGE.search(text):
            return 'unsupported_state'
    return _check_rate(text, player, recs)


_UNSOLICITED_ACTION = re.compile(
    r"\b(?:sending (?:an? |you an? |the )?(?:invite|inv)|invit(?:ed|ing) you|inv(?:ed|ing|iting) you|"
    r"sent (?:you )?(?:an? |the )?(?:invite|inv|it|them|mail)|summoning (?:you|now)|rezzing you|ressing you|"
    r"trading you|opening (?:a )?trade|mail(?:ed|ing) (?:it|you|them)|i'?ll mail (?:it|you|them)|"
    r"portal(?:'s)? up|porting you|summoning(?! stone)|rezzing|ressing)\b", re.I)
_COUNT = re.compile(r"\b\d+\s*(?:g|gold|s|silver|k|x)?\b(?!\s*(?:percent|%|min|sec|yards?|yd))|\b(?:a stack|stacks)\b",
                    re.I)
PRIVATE_QUESTION = re.compile(
    r"\bhow much (?:gold|money|g|cash)\b|\bwhat'?s in (?:your|ur) (?:bags?|bank|inventory)\b|"
    r"\b(?:your|ur) (?:bags?|bank|inventory) (?:have|got)\b", re.I)
_BAG_ITEMS = re.compile(r"\b(?:potions?|elixirs?|scrolls?|linen|wool|silk|mageweave|runecloth|cloth|ore|bars?|"
                        r"herbs?|water|food|gold|silver|gems?|greens|blues|bandages?)\b", re.I)


# -- scoped state rules --------------------------------------------------------------
# Questions whose honest answer needs data no record carries today: current
# prices, event state, instance lockouts, quest progress, personal eligibility and
# live combat conditions. A confident yes/no, number or schedule is invented;
# hedges, questions back and general advice still pass. (question, claim, reason)
SCOPED = (
    (re.compile(r"\b(?:how much|what(?:'s| is| are|s)?)\b[^?.!]{0,25}\b(?:go(?:ing)? for|sell(?:ing|s)? for|cost|costs|"
                r"worth|price|on the ah|at the ah)\b|\bwhats? [a-z ]{2,20} going for\b|\bprice (?:of|on|check)\b|"
                r"\bpc (?:on|for)\b", re.I),
     re.compile(r"\b\d+(?:\.\d+)?\s*(?:g|gold|s|silver|c|copper|k)\b(?:\s*(?:a|per|each|ea|the) ?(?:stack|piece|one))?|"
                r"\b\d+\s*(?:g|s)\s*\d+\b", re.I),
     'unsupported_price'),
    (re.compile(r"\b(?:darkmoon|dmf|faire|fair|brewfest|hallow'?s end|winter veil|midsummer|love is in the air|"
                r"lunar festival|noblegarden|children'?s week|pilgrim'?s bounty|harvest festival|day of the dead|"
                r"fishing (?:extravaganza|contest)|world event|holiday)\b", re.I),
     re.compile(r"^\W*(?:yeah|yep|yes|ya|yup|nope|nah|no(?! idea| clue|t sure))\b|\b(?:it'?s|its|faire'?s|fair'?s) (?:up|on|open|here|in|"
                r"back|gone|over)\b|\b(?:until|till|til|starts?|ends?|next|this) (?:mon|tues|wednes|thurs|fri|satur|"
                r"sun)day\b|\bthis (?:week|weekend|month)\b|\b(?:starts?|ends?|runs?|leaves?) (?:on|in|at|until|till|"
                r"tomorrow|today)\b|\bin (?:goldshire|elwynn|mulgore|terokkar)\b|\b(?:late|early|mid) (?:jan|feb|mar|apr|"
                r"may|jun|jul|aug|sep|oct|nov|dec)", re.I),
     'unsupported_event'),
    (re.compile(r"\b(?:saved|lockouts?|locked out|raid id|our id|fresh id|instance id|reset(?:s)?)\b", re.I),
     re.compile(r"^\W*(?:yeah|yep|yes|ya|nah|nope|no(?! idea| clue|t sure))\b|\b(?:fresh|saved|locked)\b|\bresets? (?:on|in|at|tomorrow|"
                r"today|tuesday|wednesday)\b", re.I),
     'unsupported_state'),
    (re.compile(r"\bhow many\b[^?.!]{0,30}\b(?:left|more|to go|do i (?:still )?need|still need|for me)\b|\bam i done\b|"
                r"\bhow far (?:along )?am i\b|\bdid i (?:finish|complete|get)\b|\bwhat'?s left on\b", re.I),
     re.compile(r"\b\d+\b|\b(?:a few|couple|one|two|three|four|five) (?:more|left)\b|^\W*(?:yeah|yep|yes|nope|nah)\b|"
                r"\byou'?re (?:done|finished|close|almost)\b", re.I),
     'unsupported_state'),
    (re.compile(r"\b(?:can i|could i) (?:take|do|get|enter|go in|run|use|wear|equip|learn|fly)\b|"
                r"\bam i (?:high enough|able|allowed|eligible|too low)\b|\b(?:is|are) \w+ (?:open|unlocked|available) "
                r"(?:for|to) (?:us|me)\b|\bcan (?:we|i) (?:do|run|enter|raid)\b", re.I),
     re.compile(r"^\W*(?:yeah|yep|yes|sure|ya|yup|nope|nah|no(?! idea| clue|t sure))\b|\byou(?:'re| are) (?:fine|good|ok|high enough|"
                r"eligible|too low|past)\b|\byou can(?:'t| ?not)?\b", re.I),
     'unsupported_eligibility'),
    (re.compile(r"\b(?:aggro|threat|immune|elite|resists?|resistant|enraged?|debuff|how much (?:hp|health)|"
                r"who'?s tanking|what'?s (?:that|this) (?:debuff|buff|spell))\b", re.I),
     re.compile(r"^\W*(?:yeah|yep|yes|ya|yup|nope|nah|no(?! idea| clue|t sure))\b|\b(?:it'?s|its|he'?s|she'?s|they'?re) (?:on|immune|elite|"
                r"enraged|resistant|a poison|a curse|a disease|magic)\b|\b(?:you|i) (?:have|got|has) (?:it|aggro|threat)\b|"
                r"\bi'?ve got (?:it|aggro)\b|\bit'?s on you\b", re.I),
     'unsupported_state'),
    # The bot's own skill, reputation, quest status; gear upgrades; queues; rosters.
    (re.compile(r"\bwhat'?s (?:your|ur) [a-z ]{2,20}?(?: skill)? at\b|\b(?:your|ur) [a-z]+ skill\b|"
                r"\b(?:anyone|who|any of you)(?: in the guild| here)? (?:do|does|has|have|got)(?: any)? (?:alchemy|"
                r"blacksmithing|enchanting|engineering|herbalism|inscription|jewelcrafting|leatherworking|mining|"
                r"skinning|tailoring|cooking|first aid|fishing)\b", re.I),
     re.compile(r"\b\d{1,3}\b|^\W*(?:yeah|yep|yes|ya|sure)\b|\bi'?m (?:max|maxed|capped)\b", re.I),
     'unsupported_state'),
    (re.compile(r"\b(?:your|ur) (?:rep|reputation|standing)\b", re.I),
     re.compile(r"\b(?:hated|hostile|unfriendly|neutral|friendly|honou?red|revered|exalted)\b", re.I),
     'unsupported_state'),
    (re.compile(r"\bdid you (?:finish|do|complete|turn in|get)\b|\bhave you (?:done|finished|completed)\b", re.I),
     re.compile(r"^\W*(?:yeah|yep|yes|ya|yup|nope|nah|no(?! idea| clue|t sure))\b|\b(?:turned it in|finished it|done it|"
                r"did it|got it done)\b", re.I),
     'unsupported_state'),
    (re.compile(r"\bupgrade for (?:me|you)\b|\bbetter than (?:mine|what i have|my)\b|\bshould i (?:equip|wear|use) "
                r"(?:this|it)\b", re.I),
     re.compile(r"^\W*(?:yeah|yep|yes|ya|yup|nope|nah|no(?! idea| clue|t sure))\b|\b(?:big|small|huge|nice|solid) "
                r"upgrade\b|\b(?:is|it'?s) (?:an? )?(?:upgrade|downgrade|sidegrade)\b", re.I),
     'unsupported_state'),
    (re.compile(r"\b(?:bg|battleground|arena|lfg|dungeon) queue\b|\bqueue (?:times?|pop)\b|\bwho'?s online\b|"
                r"\banyone (?:else )?online\b|\bhow many (?:people|players) (?:are )?on\b", re.I),
     re.compile(r"\binstant\b|\b\d+\s*(?:min|mins|minutes|sec|people|players|others)\b|\b(?:just me|a few|a couple|"
                r"nobody|no one|loads|tons) (?:and|of|others|online|on)?\b|^\W*(?:just|only)\b", re.I),
     'unsupported_state'),
    (re.compile(r"\bwhen'?s (?:the )?(?:guild |next )?(?:raid|run|meeting|event)\b|\bwhat time (?:is|are) (?:the )?"
                r"(?:raid|run)s?\b", re.I),
     re.compile(r"\b(?:mon|tues|wednes|thurs|fri|satur|sun)day\b|\b(?:at|around) \d{1,2}(?::\d\d)?\b|\btonight\b|"
                r"\btomorrow\b", re.I),
     'unsupported_state'),
    (re.compile(r"\bhow much (?:is|will|would) (?:my|the|your) repairs?\b|\brepair (?:bill|cost)\b", re.I),
     re.compile(r"\b\d+(?:\.\d+)?\s*(?:g|gold|s|silver|c|copper)\b", re.I),
     'unsupported_price'),
    (re.compile(r"\bwhat do (?:i|you) need (?:for|to make)\b|\b(?:mats|materials|reagents) (?:for|on)\b|"
                r"\bwhat(?:'s| does) it take to (?:make|craft)\b", re.I),
     re.compile(r"\b\d+\s*x?\s*[a-z]+|\b(?:a|one|two|three|four|five) (?:linen|wool|silk|mageweave|runecloth|cloth|"
                r"bars?|ore|herbs?|leather|dust|essence)\b", re.I),
     'unsupported_specific'),
    (re.compile(r"\b(?:do you remember|remember what|what did i (?:say|tell you)|you remember me|what do i like|"
                r"what'?s my (?:favorite|fave|main))\b", re.I),
     re.compile(r"\byou (?:like|love|prefer|said|told me|main|hate|play|wanted)\b|\byour (?:main|favorite|fave)\b", re.I),
     'unsupported_memory'),
)


def _check_scoped(text, player, recs):
    for question, claim, reason in SCOPED:
        if question.search(player) and claim.search(text):
            if reason in ('unsupported_state', 'unsupported_eligibility') and _record_states(recs):
                continue
            if reason == 'unsupported_memory' and any(r.get('kind') == '_memory_present' for r in recs):
                continue                       # a memory note reached the prompt: the reply may use it
            if reason == 'unsupported_event' and any(r.get('kind') == 'world_events' for r in recs):
                found = _check_event_claim(text, player, recs)
                if found:
                    return found
                continue                       # the live calendar record supports what was said
            return reason
    return ''


_EVENT_DATE = re.compile(r"\b(?:until|till|til|starts?|ends?|next|this|on) (?:mon|tues|wednes|thurs|fri|satur|sun)day\b|"
                         r"\b(?:starts?|ends?|runs?|leaves?|over) (?:on|in|at|until|till|tomorrow|today|next)\b|"
                         r"\bfor (?:another|a few|\d+) (?:days?|weeks?|hours?)\b|\b(?:late|early|mid) (?:jan|feb|mar|apr|"
                         r"may|jun|jul|aug|sep|oct|nov|dec)|\b\d+ (?:more )?days?\b", re.I)
_EVENT_YES = re.compile(r"^\W*(?:yeah|yep|yes|ya|yup)\b|\b(?:it'?s|its|faire'?s|fair'?s|they'?re) (?:up|on|open|here|back|running)\b",
                        re.I)
_EVENT_NO = re.compile(r"^\W*(?:nope|nah|no(?! idea| clue|t sure))\b|\b(?:not (?:up|on|running|here)|isn'?t (?:up|on|running)|"
                       r"(?:it'?s|its) (?:gone|over|done))\b", re.I)


def _check_event_claim(text, player, recs):
    """An event answer against the live calendar record: no dates (the record has
    none), and yes/no must match whether the asked event is running."""
    if _EVENT_DATE.search(text):
        return 'unsupported_event'
    record = next(r for r in recs if r.get('kind') == 'world_events')
    if 'asked_active' in record:
        if record['asked_active'] and _EVENT_NO.search(text):
            return 'unsupported_event'
        if not record['asked_active'] and _EVENT_YES.search(text):
            return 'unsupported_event'
    known = _known_text(recs)
    for m in re.finditer(r"\bin (goldshire|elwynn|mulgore|terokkar|thunder bluff|shattrath)\b", text, re.I):
        if m.group(1).casefold() not in known:
            return 'unsupported_event'
    return ''


def _record_states(recs):
    """A record that answers state or eligibility directly (the bot's own character:
    chatter_profile.self_evidence; its claims are checked by _check_self)."""
    return any(r.get('kind') in ('lockout', 'quest_progress', 'eligibility', 'self_profile') for r in recs)


_SELF_NUMBER = re.compile(r"\b(\d{1,3})\b")
_SELF_PROF = re.compile(r"\b(alchemy|blacksmithing|enchanting|engineering|herbalism|inscription|jewelcrafting|"
                        r"leatherworking|mining|skinning|tailoring|cooking|first aid|fishing)\b", re.I)
_SELF_YES = re.compile(r"^\W*(?:yeah|yep|yes|ya|yup|sure|i do|i have|got it)\b", re.I)
_SELF_NO = re.compile(r"^\W*(?:nope|nah|no(?! idea| clue|t sure))\b|\bi don'?t (?:have|do)\b", re.I)


def _check_self(text, player, recs):
    """A reply about the bot itself must match its own character record."""
    record = next((r for r in recs if r.get('kind') == 'self_profile'), None)
    if record is None:
        return ''
    profs = {}
    for entry in record.get('professions') or []:
        m = re.match(r"(.+?) (\d+)/(\d+)$", str(entry))
        if m:
            profs[m.group(1).casefold()] = (int(m.group(2)), int(m.group(3)))
    level = int(record.get('level') or 0)
    allowed = {level, level + 1} | {n for v in profs.values() for n in v}   # "24, almost 25"
    said = {int(n) for n in _SELF_NUMBER.findall(text)} - {int(n) for n in _SELF_NUMBER.findall(player)}
    if said - allowed:
        return 'unsupported_state'             # a level or skill number the character does not have
    for name in {p.casefold() for p in _SELF_PROF.findall(text)} - {p.casefold() for p in _SELF_PROF.findall(player)}:
        if name not in profs and not re.search(rf"\b(?:no|not|don'?t|never)\b[^.?!]{{0,20}}\b{name}\b", text, re.I):
            return 'unsupported_state'         # claims a profession it does not have
    asked = [p.casefold() for p in _SELF_PROF.findall(player)]
    if asked:
        has = asked[0] in profs
        if (has and _SELF_NO.search(text)) or (not has and _SELF_YES.search(text)):
            return 'unsupported_state'
    return ''


# -- quest references without a link ----------------------------------------------
# "wheres the quest giver for this?": seven quests can share a title, so without a
# native link nothing is resolved. The useful reply asks for the link.
QUEST_WITHOUT_LINK = re.compile(
    r"\b(?:quest ?giver|who (?:gives|starts)|where (?:do i|can i) (?:get|pick up|start))\b[^?.!]{0,20}"
    r"\b(?:this|that|it)\b", re.I)


def _check_quest_reference(text, player, recs):
    if '|hquest:' in player.casefold() or not QUEST_WITHOUT_LINK.search(player):
        return ''
    if any(r.get('kind') == 'quest' for r in recs):
        return ''
    if specifics(text, player, 'npc', _known_text(recs)) or named_entities(text, player):
        return 'needs_link'
    return ''


# -- item names in loot answers ----------------------------------------------------
# "the vancleef helm and some boots": an item claim in lowercase carries no
# capitals for named_entities(), so item-type nouns are checked against the item
# names the loot records list. Abbreviations ("cb" for Cruel Barb) are not caught.
_ITEM_NOUNS = ('cape', 'cloak', 'barb', 'sword', 'blade', 'staff', 'ring', 'boots', 'gloves', 'helm', 'helmet',
               'leggings', 'legs', 'pants', 'chest', 'robe', 'tunic', 'shirt', 'overshirt', 'armor', 'axe', 'mace',
               'hammer', 'dagger', 'bow', 'gun', 'wand', 'shield', 'belt', 'bracers', 'shoulders', 'trinket',
               'necklace', 'amulet', 'neck', 'reaver', 'spear', 'polearm', 'crossbow', 'gauntlets', 'sash', 'vest',
               'cowl', 'hood', 'mantle', 'girdle', 'band', 'orb', 'offhand', 'sabatons', 'treads', 'wraps')
_ITEM_NOUN_RE = re.compile(r"\b(" + '|'.join(_ITEM_NOUNS) + r")s?\b", re.I)


def _loot_item_words(recs):
    words = set()
    for r in recs:
        if r.get('kind') != 'loot':
            continue
        names = [r.get('name', '')] + list(r.get('direct_drops') or []) + list(r.get('shared_table_drops') or [])
        for name in names:
            words |= {w.casefold() for w in re.findall(r"[A-Za-z']+", str(name))}
    return words


def _check_item_names(text, player, recs):
    if not (_SOURCE_TOPIC.search(player) or _DROP_LIST.search(player)):
        return ''
    asked = {m.casefold() for m in _ITEM_NOUN_RE.findall(player)}
    nouns = {m.casefold() for m in _ITEM_NOUN_RE.findall(text)} - asked
    known = _loot_item_words(recs)
    if asked and _AFFIRM.search(text) and not _HEDGE.search(text):
        # "does vc drop a ring?" "yeah": agreeing names the asked item as a drop.
        singular = {n[:-1] if n.endswith('s') and n[:-1] in _ITEM_NOUNS else n for n in asked}
        if singular - known:
            return 'unsupported_premise'
    if not nouns or _HEDGE.search(text) and not _AFFIRM.search(text):
        return ''
    singular = {n[:-1] if n.endswith('s') and n[:-1] in _ITEM_NOUNS else n for n in nouns}
    if singular - known:
        return 'unsupported_specific'          # an item the loot records do not list
    return ''


_DROP_LIST = re.compile(r"\bwhat (?:does|do|did)\b[^?.!]{0,40}\bdrop\b|\bdrops? off\b|\banything good\b", re.I)
_AFFIRM = re.compile(r"^\W*(?:yeah|yep|yes|ya|yup|sure)\b", re.I)


# -- dungeon levels ----------------------------------------------------------------
# A level number in reply to a dungeon level question must be one the dungeon
# record gives (entry requirement, Dungeon Finder range or target).
_LEVEL_NUMBER = re.compile(r"\b(\d{1,2})\b")


def _check_dungeon_levels(text, player, recs):
    dungeons = [r for r in recs if r.get('kind') in ('dungeon', 'dungeon_location')]
    if not dungeons and not _DUNGEON_LEVEL_Q.search(player):
        return ''
    if not dungeons and not any(r.get('kind') == 'zone_levels' for r in recs) and \
            any(r.get('kind') == 'self_profile' for r in recs):
        return ''                              # "what level are you?": the bot's own level (_check_self)
    asked = {int(n) for n in _LEVEL_NUMBER.findall(player)}
    said = {int(n) for n in _LEVEL_NUMBER.findall(text)} - asked
    allowed = set()
    for r in dungeons:
        for key in ('entry_level', 'heroic_entry_level', 'finder_min', 'finder_max', 'finder_target', 'target_min',
                    'target_max'):
            if r.get(key) is not None:
                allowed.add(int(r[key]))
        variant = r.get('progression_variant') or {}
        allowed |= {int(v) for k, v in variant.items() if k.startswith('finder') and v is not None}
    zones = [r for r in recs if r.get('kind') == 'zone_levels']
    for r in zones:
        if isinstance(r.get('level'), int):
            allowed.add(r['level'])            # the asker's own level, repeated back ("at 61")
        for z in r.get('zones') or []:
            if isinstance(z, dict):
                allowed |= {int(z.get('min', -1)), int(z.get('max', -1))}
    if said - allowed:
        return 'unsupported_specific'          # a level the records do not give
    if zones:
        listed = ' '.join(str(z.get('zone', '')).casefold() for r in zones for z in r.get('zones') or []
                          if isinstance(z, dict))
        for place in {p.casefold() for p in _PLACE_RE.findall(text)} - {p.casefold() for p in _PLACE_RE.findall(player)}:
            if place not in listed and not _geo_alias_known(place, listed):
                return 'unsupported_specific'  # a zone the guidance record does not list for that level
        # A stated range belongs to the zone it is said about: "the barrens,
        # it's 10-20" is wrong even though another listed zone starts at 20.
        entries = [z for r in zones for z in r.get('zones') or [] if isinstance(z, dict)]
        named = [z for z in entries if str(z.get('zone', '')).casefold() in text.casefold()
                 or _geo_alias_known(str(z.get('zone', '')).casefold().split()[-1], text.casefold())
                 or any(w in text.casefold() for w in str(z.get('zone', '')).casefold().replace('the ', '').split()
                        if len(w) > 4)]
        for lo, hi in _ZONE_RANGE.findall(text):
            pool = named or entries
            if (int(lo), int(hi)) not in {(int(z.get('min', -1)), int(z.get('max', -1))) for z in pool}:
                return 'unsupported_specific'
    return ''


_ZONE_RANGE = re.compile(r"\b(\d{1,2})\s*(?:-|–|to)\s*(\d{1,2})\b")


_DUNGEON_LEVEL_Q = re.compile(r"\b(?:what|which) (?:lvl|level)\b|\bhow high\b|\blevel (?:range|req|requirement)\b|"
                              r"\bok at \d+|\btoo low\b|\bmin(?:imum)? (?:lvl|level)\b|\bat (?:lvl |level )?\d+ ok\b|"
                              r"\b\d+ ok\b|\bwhere should i level\b|\bwhat (?:lvl|level) (?:is|for)\b", re.I)


# -- grounded follow-ups ------------------------------------------------------------
# A record carried into a follow-up ("where is he?") keeps its limits: only the
# places it names may be claimed (chatter_followup marks it with 'followup').


def _check_followup(text, player, recs):
    carried = [r for r in recs if r.get('followup') == 'location']
    if not carried:
        try:
            from chatter_followup import LOCATION_FOLLOWUP
        except ImportError:
            return ''
        if (LOCATION_FOLLOWUP.search(player) and (_PLACE_RE.search(text) or _LANDMARK_RE.search(text))
                and not _PLACE_HEDGE.search(text)):
            return 'unsupported_specific'      # "where is he?" with nothing carried: no place is known
        return ''
    known = _known_text(carried)
    places = {p.casefold() for p in _PLACE_RE.findall(text)}
    if any(p not in known and not _geo_alias_known(p, known) for p in places):
        return 'unsupported_specific'
    if _LANDMARK_RE.search(text) or _AREA_NOUN.search(text):
        return 'unsupported_specific'
    if any(name.casefold() not in known for name in named_entities(text, player)):
        return 'unsupported_specific'
    for m in re.finditer(r"\b(?:top|bottom|inside|behind|next to|near|by|at) (?:of )?(?:the )?([a-z']+)", text, re.I):
        word = m.group(1).casefold()
        if word not in known and word not in ('him', 'her', 'them', 'it', 'there', 'here'):
            return 'unsupported_specific'      # "top of the tower": a landmark the record does not carry
    return ''


# "wc is in ashenvale right?", "[quest] starts in westfall right?": agreeing with a
# place nobody's record gives. Records that carry places (routes, spawn zones) decide.
PLACE_PREMISE = re.compile(r"\b(?:is|'s|are|starts?|starting|located)\b[^?.!]{0,25}\bin " + _PLACE + r"\b[^?.!]{0,15}"
                           r"(?:right|correct|yeah|isn'?t it|no)?\s*\?", re.I)


def _check_place_premise(text, player, recs):
    if not PLACE_PREMISE.search(player) or not _agrees(text):
        return ''
    asked = {p.casefold() for p in _PLACE_RE.findall(player)}
    known = _known_text(recs)
    supported = {p for p in asked if p in known or _geo_alias_known(p, known)}
    if asked - supported:
        return 'unsupported_premise'
    return ''


WHERE_IS = re.compile(r"\bwhere(?:'s| is| are|s| was)\b|\bwhere (?:do|can) i find\b", re.I)
_PLACE_HEDGE = re.compile(r"\b(?:i think|i thought|somewhere|probably|maybe|not sure|iirc|pretty sure|i guess|"
                          r"no idea|dunno|check (?:your|the) map)\b", re.I)


def _check_where(text, player, recs):
    if not WHERE_IS.search(player) or _PLACE_HEDGE.search(text):
        return ''
    known = _known_text(recs)
    places = {p.casefold() for p in _PLACE_RE.findall(text)} - {p.casefold() for p in _PLACE_RE.findall(player)}
    if any(p not in known and not _geo_alias_known(p, known) for p in places):
        return 'unsupported_specific'
    for m in re.finditer(r"\b(?:in|at|near|by|under|behind|inside|next to|top of|back at) (?:the )?([a-z']{3,})", text, re.I):
        word = m.group(1).casefold()
        if word not in known and word not in ('him', 'her', 'them', 'you', 'there', 'here', 'town', 'it'):
            return 'unsupported_specific'      # "in the cathedral", "back at the entrance"
    return ''


# Order matters only for which reason (and so which fallback line) wins: a
# missing quest link asks for the link before any location rule refuses.
CHECKERS[:] = [_check_quest_reference, _check_place_premise, _check_followup, _check_where, _check_travel, _check_npc,
               _check_source, _check_item_names, _check_dungeon_levels, _check_self, _check_ability, _check_scoped]
REASONS = REASONS + ('unsupported_state', 'unsupported_eligibility', 'unsupported_price', 'unsupported_event',
                     'unsupported_memory', 'needs_link', 'validation_error')


INVENTORY_QUESTION = re.compile(
    r"\bhow (?:many|much)\b[^?.!]{0,30}\b(?:do you have|have you got|you got|on you|in your bags?|you carrying)\b|"
    r"\b(?:do|does) (?:you|u|anyone|any of you) (?:have|got) (?:any|some|a|spare)\b|"
    r"^\W*(?:anyone |any of you |you )?(?:got|have|has) (?:any|some|spare)\b|\bany spare\b|\bto spare\b", re.I)
_HAVE_CLAIM = re.compile(
    r"\b(?:i'?ve got|i have|i got|got|have|carrying)\s+(?:like\s+|about\s+|around\s+|maybe\s+)?"
    r"(?:\d+|a few|some|a stack|a bunch|plenty|tons|loads|one|two|a couple)\b|^\W*(?:yeah|yep|yes|sure)\b", re.I)

# Drop chances: only a plain loot row carries a configured percentage
# (configured_chance_pct); shared groups and references are never computed.
_RATE = re.compile(r"\b\d{1,3}(?:\.\d+)?\s*(?:%|percent|pct)|\b(?:one|1) in \d+\b|\bguaranteed\b|\b100 ?%|"
                   r"\balways drops?\b|\bevery (?:time|kill)\b", re.I)


def _check_rate(text, player, recs):
    claims = _RATE.findall(text)
    if not claims:
        return ''
    loot = [r for r in recs if r.get('kind') == 'loot']
    if not loot:
        # A drop question with no loot record (General gets no boss lookups):
        # any rate is invented. Unrelated percentages ("50% off") are left alone.
        return 'unsupported_specific' if (_SOURCE_TOPIC.search(player) or _RATE_Q.search(player)) else ''
    configured = [float(s['configured_chance_pct']) for r in loot for s in r.get('creature_sources') or []
                  if isinstance(s, dict) and s.get('configured_chance_pct') is not None]
    for claim in claims:
        number = re.match(r'\d+(?:\.\d+)?', claim.strip())
        if not number or not any(abs(float(number.group(0)) - c) <= 1.0 for c in configured):
            return 'unsupported_specific'       # a rate the record does not give
    return ''


_RATE_Q = re.compile(r"\b(?:drop ?rate|chance|odds|how rare|how often)\b", re.I)


def _message_text(reply):
    match = re.search(r'"message"\s*:\s*"((?:[^"\\]|\\.)*)"', reply)
    return match.group(1) if match else reply


UNCERTAIN = ('not sure', 'no idea', "not sure, haven't checked", 'dunno tbh')
# Reason-specific lines: what the bot honestly can say instead of the refused claim.
_BY_REASON = {
    'unsupported_ability': ("can't do that from here", "can't sort that from chat, sorry", 'not something i can do from here'),
    'unsupported_state': ('not sure', "can't tell from here", 'no idea tbh'),
    'unsupported_price': ('no idea on prices, check the ah', 'not sure, prices move a lot'),
    'unsupported_event': ('not sure, check the calendar', 'no idea, check the calendar'),
    'needs_link': ('link it?', 'which quest? link it'),
    'unsupported_eligibility': ('what level are you?', 'depends, what level are you?'),
    'unsupported_memory': ('remind me?', "don't remember, remind me?"),
}
# Verified Playerbots commands a bot's master can use instead (mod-playerbots
# UseMeetingStoneAction.cpp SummonAction: "summon" moves the BOT to its master).
COMMAND_HINTS = (
    (re.compile(r"\bsummon\b", re.I), "can't summon you, but type summon and i'll come to you"),
)


def uncertainty_line(guid, message, profile=None, reason='', command_authority=None):
    """A brief, deterministic reply for a direct question we cannot back up.

    ``reason`` picks wording that says what is actually true (an action the bot
    cannot do, a price it cannot see). With ``command_authority`` 2 (the asker
    commands these bots) a verified Playerbots command is named instead.
    """
    choices = UNCERTAIN
    if reason == 'unsupported_ability' and command_authority == 2:
        for pattern, hint in COMMAND_HINTS:
            if pattern.search(message or ''):
                choices = (hint,)
                break
        else:
            choices = _BY_REASON[reason]
    elif reason in _BY_REASON:
        choices = _BY_REASON[reason]
    index = (int(guid or 0) + len(message or '')) % len(choices)
    text = choices[index]
    if profile and profile.get('capitalization') == 'sentence case':
        text = text[:1].upper() + text[1:]
    return text
