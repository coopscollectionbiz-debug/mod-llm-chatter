"""Chatter 2.0 social decision layer for reactive turns.

Before any lookup or model call, decide:

1. Is a response warranted (or is silence more natural)?
2. Who is being addressed?
3. Which eligible bot is the most appropriate single responder?
4. Has the conversation already moved on, or was the question answered?

Patch 1's ``select_party_responder`` remains the admission gate: it rejects
acknowledgments, lines aimed at another human and non-question chatter,
and honours a directly addressed bot. This layer adds deterministic
re-ranking of *unaddressed* turns (firsthand evidence, role relevance,
interests, familiarity, least-recent participation, GUID tie-break) and
transcript-based supersession and duplicate-question checks. It never
selects more than one responder, so the Patch 1 invariant of at most one
reactive Party reply per eligible turn is preserved.
"""

from dataclasses import dataclass, field
import re

from chatter_reactive import select_party_responder

_NORMALIZE = re.compile(r'[^a-z0-9 ]+')
_HEAL = re.compile(r'\b(heal|heals|healer|mana|oom|drink|rez|res)\b', re.I)
_TANK = re.compile(r'\b(tank|aggro|pull|taunt|patrol|pat)\b', re.I)
_RARE = re.compile(r'\brares?\b', re.I)
_INTEREST_BY_INTENT = {
    'quest_starter': 'quests', 'quest_ender': 'quests', 'quest_info': 'quests', 'quest_eligibility': 'quests',
    'item_source': 'dungeons', 'boss_drop': 'dungeons', 'boss_list': 'dungeons', 'item_info': 'economy',
    'npc_service': 'professions',
}


@dataclass
class Decision:
    respond: bool
    bot: dict = None
    addressed: bool = False
    reason: str = ''
    scores: dict = field(default_factory=dict)


def normalize(text):
    return ' '.join(_NORMALIZE.sub(' ', (text or '').casefold()).split())


def _turn_position(history, player_guid, message):
    """Index of this turn's own line in the scoped transcript, newest match."""
    target = normalize(message)
    for index in range(len(history) - 1, -1, -1):
        line = history[index]
        if (not line.get('is_bot') and int(line.get('speaker_guid') or 0) == int(player_guid)
                and normalize(line.get('message')) == target):
            return index
    return None


def superseded(history, player_guid, message):
    """A newer human line in the same audience means the moment has passed."""
    position = _turn_position(history, player_guid, message)
    if position is None:
        return False
    return any(not line.get('is_bot') for line in history[position + 1:])


# -- Party: does a newer human line resolve the pending question? -----------------
# Mirrors LLMChatterDeliveryPolicy::ShapePartyLine / PartyLineResolves (C++
# delivery check); tools/tests/test_party_resolution.py keeps them in step.
_WH = frozenset({'what', 'where', 'who', 'whom', 'whose', 'which', 'when', 'why', 'how', 'wheres', 'whats', 'hows'})
_ANSWER_LEAD = frozenset({'yes', 'yeah', 'yep', 'yup', 'yea', 'ya', 'yah', 'ye', 'no', 'nope', 'nah', 'naw', 'sure',
                          'ofc', 'correct', 'affirmative', 'negative'})
_TOPIC_STOP = frozenset({
    'the', 'and', 'you', 'your', 'are', 'for', 'can', 'any', 'anyone', 'does', 'did', 'was', 'were',
    'will', 'would', 'should', 'could', 'have', 'has', 'had', 'that', 'this', 'with', 'what', 'where',
    'who', 'whom', 'whose', 'which', 'when', 'why', 'how', 'wheres', 'whats', 'hows', 'all', 'not',
    'but', 'get', 'got', 'just', 'now', 'too', 'out', 'off', 'its', "it's", "i'm", 'im', 'yeah', 'yes',
    'nah', 'nope', 'yep', 'yup', 'sure', 'lol', 'lmao', 'omg', 'idk', 'hmm', 'hmmm', 'brb', 'tbh',
    'there', 'here', 'then', 'them', 'they', 'him', 'her', 'his', 'she', 'our', "we're", "you're",
    "don't", 'dont', "isn't", 'go', 'one', 'some', 'also', 'really', 'still', 'about', 'from', 'into',
    'like', 'know', 'need', 'want', 'going', 'gonna', 'let', 'lets', "let's", 'ok', 'okay', 'good'})
_UNSURE = frozenset({'idea', 'clue', 'idk', 'dunno', 'clueless'})
_PARTY_WORD = re.compile(r"[A-Za-z'\u0080-\U0010ffff]+")


@dataclass
class LineShape:
    question: bool = False
    polar: bool = False
    answer_lead: bool = False
    withdrawal: bool = False
    topic: tuple = ()


def shape_line(text):
    text = text or ''
    words = [w.strip("'").casefold() for w in _PARTY_WORD.findall(text)]
    words = [w for w in words if w][:64]
    question = '?' in text or bool(words and words[0] in _WH)
    withdrawal = False
    topic = []
    for i, w in enumerate(words):
        nxt = words[i + 1] if i + 1 < len(words) else ''
        if (w in ('nvm', 'nevermind', 'nm') or (w == 'never' and nxt == 'mind')
                or (w in ('found', 'got', 'figured') and nxt == 'it') or (w == 'forget' and nxt == 'it')
                or (w == 'all' and nxt == 'good')):
            withdrawal = True
        if len(w.encode('utf-8')) >= 3 and w not in _TOPIC_STOP and w not in topic and len(topic) < 16:
            topic.append(w)
    # "no idea", "not sure": an uncertainty lead is not an answer (mirrors C++).
    head = words[1:4]
    answer_lead = (bool(words and words[0] in _ANSWER_LEAD) and not any(w in _UNSURE for w in head)
                   and not any(a == 'not' and b == 'sure' for a, b in zip(head, head[1:])))
    return LineShape(question, question and not any(w in _WH for w in words),
                     answer_lead, withdrawal, tuple(topic))


def line_resolves(pending, asker_guid, later, later_guid):
    """True when ``later`` (a newer human line) resolves the ``pending`` question."""
    if int(later_guid) == int(asker_guid):
        return later.withdrawal
    if pending.polar and later.answer_lead:
        return True
    if later.question:
        return False
    shared = len(set(pending.topic) & set(later.topic))
    return shared >= (1 if len(pending.topic) == 1 else 2)


def party_superseded(history, player_guid, message):
    """Why a Party or General turn should stay silent because of newer human lines, or ''.

    A question stays open through an unrelated aside or an ambiguous
    interjection; only a line that resolves it silences the reply
    (``answered_by_human``). A non-question turn keeps the content-blind rule
    (``conversation_moved_on``). Used by :func:`decide_party` and
    :func:`decide_general`.
    """
    position = _turn_position(history, player_guid, message)
    if position is None:
        return ''
    later = [line for line in history[position + 1:] if not line.get('is_bot')]
    if not later:
        return ''
    pending = shape_line(message)
    if not pending.question:
        return 'conversation_moved_on'
    for line in later:
        if line_resolves(pending, player_guid, shape_line(line.get('message')), int(line.get('speaker_guid') or 0)):
            return 'answered_by_human'
    return ''


def _prior_line(history, player_guid, message):
    """The line just before this turn in the scoped transcript (or None)."""
    position = _turn_position(history, player_guid, message)
    if not position:
        return None
    return history[position - 1]


def _seconds_between(earlier, later):
    try:
        return abs((later['created_at'] - earlier['created_at']).total_seconds())
    except (KeyError, TypeError, AttributeError):
        return None


def human_exchange(history, player_guid, message, window_seconds=120):
    """A statement answering another human: the line before it is theirs.

    "sent" after "inv me" is between two people; a bot replying to it reads as
    eavesdropping. Questions are never a human exchange here.
    """
    if '?' in (message or ''):
        return False
    prior = _prior_line(history, player_guid, message)
    if not prior or prior.get('is_bot') or int(prior.get('speaker_guid') or 0) == int(player_guid):
        return False
    position = _turn_position(history, player_guid, message)
    gap = _seconds_between(prior, history[position])
    return gap is None or gap <= window_seconds


# A conversation thread: the bot that most recently answered this player keeps
# the player's next unnamed lines, across other people's lines in between, for
# THREAD_SECONDS after its last reply. Used by Party, General and Guild.
THREAD_SECONDS = 90
_THREAD_LOOKBACK = 14
# Lines meant for everyone, not the thread partner ("anyone know...", "you guys").
_GROUP_ADDRESS = re.compile(r"\b(?:anyone|anybody|any of you|everyone|everybody|you guys|you all|y'?all|"
                            r"all of you|guys|folks|someone)\b", re.I)


def addresses_group(message):
    return bool(_GROUP_ADDRESS.search(message or ''))


def continues_conversation(message, other_humans=()):
    """A line that can carry an ongoing thread: not a bare acknowledgement
    ("ok", "thx", "lol"), not opening with another human's name."""
    from chatter_reactive import _ACK
    text = (message or '').strip().casefold()
    if not text or _ACK.fullmatch(text.rstrip('.!? ')):
        return False
    for name in other_humans or ():
        if re.match(rf"^@?{re.escape(str(name).casefold())}\b", text):
            return False
    return len(text.split()) >= 2


def thread_partner(history, player_guid, message, candidate_guids, window=THREAD_SECONDS):
    """Guid of the bot this player is in a conversation with, or 0.

    Scanning back from the player's turn: the newest bot line whose nearest
    earlier human line is this player's is the partner, if it came within
    ``window`` seconds of the turn (lines without timestamps count only when
    within the lookback) and that bot can speak now (``candidate_guids``).
    A line addressed to the whole group starts no thread.
    """
    if addresses_group(message):
        return 0
    position = _turn_position(history, player_guid, message)
    end = position if position is not None else len(history)
    turn = history[position] if position is not None else None
    start = max(0, end - _THREAD_LOOKBACK)
    for j in range(end - 1, start - 1, -1):
        line = history[j]
        if not line.get('is_bot'):
            continue
        asker = next((history[k] for k in range(j - 1, start - 1, -1) if not history[k].get('is_bot')), None)
        if not asker or int(asker.get('speaker_guid') or 0) != int(player_guid):
            continue
        if turn is not None:
            gap = _seconds_between(line, turn)
            if gap is not None and gap > window:
                return 0
        guid = int(line.get('speaker_guid') or 0)
        return guid if guid in {int(g) for g in candidate_guids} else 0
    return 0


def thread_holder(history, player_guid, message, bots):
    """The bot this turn continues (Party): the player's thread partner (thread_partner)."""
    guid = thread_partner(history, player_guid, message, [b['bot_guid'] for b in bots])
    return next((bot for bot in bots if int(bot['bot_guid']) == guid), None) if guid else None


def already_answered(history, player_guid, message, window=6):
    """The same person asked the same thing very recently and a bot replied."""
    target = normalize(message)
    if len(target) < 6:
        return False
    position = _turn_position(history, player_guid, message)
    earlier = history[:position] if position is not None else history
    earlier = earlier[-window:]
    for index, line in enumerate(earlier):
        if (not line.get('is_bot') and int(line.get('speaker_guid') or 0) == int(player_guid)
                and normalize(line.get('message')) == target):
            return any(reply.get('is_bot') for reply in earlier[index + 1:])
    return False


def score_candidates(message, bots, intents=(), firsthand=(), familiarity=None, profiles=None):
    """Deterministic suitability scores for an unaddressed question."""
    familiarity = familiarity or {}
    profiles = profiles or {}
    wanted_roles = set()
    if _HEAL.search(message or ''):
        wanted_roles.add('healer')
    if _TANK.search(message or ''):
        wanted_roles.add('tank')
    interests = {_INTEREST_BY_INTENT[i.kind] for i in intents if i.kind in _INTEREST_BY_INTENT}
    scores = {}
    for bot in bots:
        guid = int(bot['bot_guid'])
        profile = profiles.get(guid) or {}
        score = 0.0
        if guid in firsthand:
            score += 60  # it can actually see/knows the thing being asked about
        if (bot.get('role') or '').casefold() in wanted_roles:
            score += 40
        if interests & set(profile.get('gameplay_interests', ())):
            score += 12
        if profile:
            score += profile.get('helpfulness', 50) / 10 + profile.get('talkativeness', 50) / 20
        score += min(10.0, float(familiarity.get(guid, 0)) / 10)
        # Spread replies: penalise whoever spoke most recently in this audience.
        score -= 8 * float(bot.get('last_reply') or 0)
        scores[guid] = round(score, 2)
    return scores


def decide_party(message, bots, other_humans=(), history=(), player_guid=0, intents=(), live=None,
                 familiarity=None, profiles=None, command_authority=None):
    """One responder or silence for a Party turn."""
    from chatter_group import _is_playerbot_command
    # Defence in depth: C++ ingress and the handler already drop commands.
    # "@heal follow" is a selector command; "@Thrall how are you" is chat.
    # command_authority: what this sender can make the group's bots run.
    if _is_playerbot_command(message or '', command_authority):
        return Decision(False, reason='playerbot_command')
    from chatter_group import is_addon_announcement
    if is_addon_announcement(message):
        return Decision(False, reason='addon_message')
    history = list(history or ())
    moved_on = party_superseded(history, player_guid, message)
    if moved_on:
        return Decision(False, reason=moved_on)
    selection = select_party_responder(message, bots, other_humans)
    if selection is None:
        # An ordinary line ("haha yeah that pull was rough") selects nobody,
        # but inside a live conversation it is for the thread partner. A bare
        # acknowledgement or a line opening with another human's name is not.
        holder = thread_holder(history, player_guid, message, bots)
        if holder is not None and continues_conversation(message, other_humans) \
                and not human_exchange(history, player_guid, message) \
                and not already_answered(history, player_guid, message):
            return Decision(True, holder, False, 'continues_thread')
        return Decision(False, reason='not_addressed_to_bots')
    bot, addressed = selection
    if addressed:
        return Decision(True, bot, True, 'directly_addressed')
    if already_answered(history, player_guid, message):
        return Decision(False, reason='already_answered')
    holder = thread_holder(history, player_guid, message, bots)
    wanted = (({'healer'} if _HEAL.search(message or '') else set())
              | ({'tank'} if _TANK.search(message or '') else set()))
    firsthand = set()
    if live and _RARE.search(message or ''):
        from chatter_live import firsthand_holders
        firsthand = firsthand_holders(live)
    # The thread partner keeps the conversation ("nice, do you need linen?" a
    # minute after Selwyn's answer is still for Selwyn) unless another bot is
    # clearly the one to answer this line: the role asked for, or a bot that
    # can see what is asked about when the partner cannot. That bot joins in
    # for this line (one reply per line, as always) and the thread follows it.
    # A role word in a statement inside the thread ("that pull was rough") is
    # conversation, not a request for the tank; questions still go by role.
    asks_role = bool(wanted) and '?' in (message or '')
    if (holder is not None and (not asks_role or (holder.get('role') or '').casefold() in wanted)
            and (not firsthand or int(holder['bot_guid']) in firsthand)):
        return Decision(True, holder, False, 'continues_thread')
    scores = score_candidates(message, bots, intents, firsthand, familiarity, profiles)
    best = max(bots, key=lambda b: (scores.get(int(b['bot_guid']), 0), -int(b['bot_guid'])))
    reason = ('firsthand_evidence' if int(best['bot_guid']) in firsthand
              else 'role_relevance' if best.get('role') and best is not bot and scores else 'best_fit')
    return Decision(True, best, False, reason, scores)


def decide_general(message, history=(), player_guid=0):
    """Silence a General turn whose moment passed or that bots already answered.

    General is zone-wide. A question stays open through an unrelated aside;
    a newer human line that resolves it (an answer, or the asker withdrawing)
    silences the reply (``answered_by_human``), the same rule the worldserver
    applies at delivery. A non-question turn keeps the content-blind rule
    (``conversation_moved_on``). The same person repeating a question a bot
    just answered is also noise. Responder choice stays with the handler.
    """
    from chatter_group import _is_playerbot_command
    if _is_playerbot_command(message or ''):
        return Decision(False, reason='playerbot_command')
    from chatter_group import is_addon_announcement
    if is_addon_announcement(message):
        return Decision(False, reason='addon_message')
    history = list(history or ())
    moved_on = party_superseded(history, player_guid, message)
    if moved_on:
        return Decision(False, reason=moved_on)
    if already_answered(history, player_guid, message):
        return Decision(False, reason='already_answered')
    if human_exchange(history, player_guid, message):
        return Decision(False, reason='human_exchange')
    return Decision(True, reason='general_turn')


def decide_whisper(message):
    """Whispers have one fixed recipient; only acknowledgments stay silent."""
    from chatter_reactive import _ACK
    text = (message or '').strip().casefold().rstrip('.!? ')
    if not text or _ACK.fullmatch(text):
        return Decision(False, reason='acknowledgment')
    return Decision(True, reason='whisper_recipient', addressed=True)
