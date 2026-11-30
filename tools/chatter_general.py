"""
Chatter General - General channel reactions.

When a real player types in General channel, nearby
bots react with statements or conversations, making
the world feel alive and interactive.

Zone-scoped: history per zone, cooldowns per zone,
bot selection by zone.
"""

from chatter_personality import willing_to_speak
from chatter_trace import record as trace

import logging
import random
import re
import time

# Module-level config defaults (set by init_general_config)
_chat_history_limit = 10
_spice_count = 2
_extended_conv_chance = 40
_extended_max_messages = 3

from chatter_shared import (
    call_llm, cleanup_message, strip_speaker_prefix,
    get_chatter_mode, get_class_name, get_race_name,
    get_race_faction,
    get_gender_label,
    build_race_class_context, parse_extra_data,
    calculate_dynamic_delay,
    find_addressed_bot,
    should_reply_to_optional_casual,
    build_conversational_scale_guidance,
    brief_casual_response_fits,
    build_brief_casual_repair_prompt,
    insert_chat_message,
    build_anti_repetition_context,
    get_recent_zone_messages,
    append_json_instruction,
    parse_single_response,
    should_include_action,
    _extend_zone_delivery_window,
    get_zone_flavor,
    get_zone_name,
    get_player_zone,
    build_zone_metadata,
    build_talent_context,
    shorten_chat_message,
)
from chatter_prompts import (
    pick_random_tone,
    pick_random_mood,
    maybe_get_creative_twist,
    build_environmental_context_lines,
    pick_personality_spices,
)
from chatter_mode import (
    build_player_chat_guidance,
    build_player_identity,
    resolve_player_personality,
)
from chatter_constants import (
    RACE_SPEECH_PROFILES,
    LENGTH_HINTS, RP_LENGTH_HINTS,
)
from chatter_links import resolve_and_format_links
from chatter_db import (
    fail_event,
    get_character_info_by_name,
    mark_event,
)
from chatter_reactive import recent_transcript
from chatter_group_general_reaction import (
    maybe_queue_group_general_reaction,
)

logger = logging.getLogger(__name__)


def init_general_config(config):
    """Initialize module-level config values."""
    global _chat_history_limit, _spice_count
    try:
        raw = config.get(
            'LLMChatter.GeneralChat.HistoryLimit',
            config.get(
                'LLMChatter.ChatHistoryLimit', 10
            )
        )
        val = int(raw)
    except (ValueError, TypeError):
        val = 10
    _chat_history_limit = max(1, min(val, 50))
    try:
        _spice_count = int(config.get(
            'LLMChatter.PersonalitySpiceCount', 2
        ))
        _spice_count = max(0, min(_spice_count, 5))
    except Exception:
        logger.error(
            "Failed to parse PersonalitySpiceCount",
            exc_info=True,
        )
        _spice_count = 2

    global _extended_conv_chance, _extended_max_messages
    try:
        _extended_conv_chance = int(config.get(
            'LLMChatter.GeneralChat.'
            'ExtendedConversationChance', 40
        ))
        _extended_conv_chance = max(
            0, min(_extended_conv_chance, 100)
        )
    except (ValueError, TypeError):
        _extended_conv_chance = 40
    try:
        _extended_max_messages = int(config.get(
            'LLMChatter.GeneralChat.'
            'ExtendedMaxMessages', 3
        ))
        _extended_max_messages = max(
            3, min(_extended_max_messages, 8)
        )
    except (ValueError, TypeError):
        _extended_max_messages = 3



def _pick_length_hint(mode):
    """Pick a random length hint."""
    if mode != 'roleplay':
        return 'Length: follow your persistent profile; stay under 150 characters.'
    is_rp = (mode == 'roleplay')
    pool = RP_LENGTH_HINTS if is_rp else LENGTH_HINTS
    hint = random.choice(pool)
    long_chance = 15 if is_rp else 12
    if random.randint(1, 100) <= long_chance:
        return (
            f"Length: {hint}\n"
            f"Length mode: longer allowed "
            f"(up to ~150 chars max) — one "
            f"sentence\n"
            f"HARD LIMIT: Never exceed 150 "
            f"characters total"
        )
    return (
        f"Length: {hint}\n"
        f"Length mode: short/medium only "
        f"(avoid long messages)\n"
        f"HARD LIMIT: Never exceed 150 "
        f"characters total"
    )



def _get_general_chat_history(
    db, zone_id, limit=None, faction=""
):
    """Get recent General channel messages for a zone.
    Returns oldest-first for natural prompt reading.
    """
    if limit is None:
        limit = _chat_history_limit
    cursor = db.cursor(dictionary=True)
    from chatter_constants import race_sql_filter
    race_filter = race_sql_filter(faction)
    # Faction-scoped history fails closed: a speaker whose
    # character row cannot establish a faction is not prompt context.
    character_join = (
        'JOIN characters c ON c.name = h.speaker_name'
        if race_filter else ''
    )
    cursor.execute(f"""
        SELECT h.speaker_name, h.is_bot, h.message
        FROM llm_general_chat_history h
        {character_join}
        WHERE h.zone_id = %s
          {race_filter}
        ORDER BY h.id DESC
        LIMIT %s
    """, (zone_id, limit))
    rows = cursor.fetchall()
    return list(reversed(rows))


def _format_general_history(history):
    """Format General chat history for prompts."""
    if not history:
        return ""
    lines = []
    for msg in history:
        name = msg['speaker_name']
        text = msg['message']
        if msg['is_bot']:
            lines.append(f"  {name}: {text}")
        else:
            lines.append(
                f"  {name} (player): {text}"
            )
    return (
        "\nRecent General channel chat:\n"
        + '\n'.join(lines)
    )


def _store_general_chat(
    db, zone_id, speaker_name, is_bot, message
):
    """Store a message in General chat history
    and prune old messages per zone.
    """
    cursor = db.cursor()
    cursor.execute("""
        INSERT INTO llm_general_chat_history
        (zone_id, speaker_name, is_bot, message)
        VALUES (%s, %s, %s, %s)
    """, (
        zone_id, speaker_name,
        1 if is_bot else 0, message[:500]
    ))
    db.commit()

    # Prune to keep recent messages per zone
    cursor.execute("""
        DELETE FROM llm_general_chat_history
        WHERE zone_id = %s AND id NOT IN (
            SELECT id FROM (
                SELECT id
                FROM llm_general_chat_history
                WHERE zone_id = %s
                ORDER BY id DESC
                LIMIT %s
            ) AS keep
        )
    """, (zone_id, zone_id, _chat_history_limit))
    db.commit()


def _get_bot_info(db, bot_guid):
    """Fetch bot class/race/level from characters."""
    cursor = db.cursor(dictionary=True)
    cursor.execute("""
        SELECT name, class, race, level, gender
        FROM characters
        WHERE guid = %s
    """, (bot_guid,))
    return cursor.fetchone()


def _filter_player_general_candidates(
    db, player_faction, bot_guids, bot_names,
):
    """Keep speakers visible in the player's General channel."""
    if not player_faction:
        logger.warning(
            "[GEN-FLOW] cannot resolve player faction"
        )
        return [], []

    candidates = []
    for bot_guid, bot_name in zip(bot_guids, bot_names):
        try:
            candidates.append((int(bot_guid), bot_name))
        except (TypeError, ValueError):
            continue
    if not candidates:
        return [], []

    cursor = db.cursor(dictionary=True)
    placeholders = ', '.join(['%s'] * len(candidates))
    cursor.execute(f"""
        SELECT guid, race
        FROM characters
        WHERE guid IN ({placeholders})
    """, tuple(guid for guid, _name in candidates))
    rows = cursor.fetchall()
    cursor.close()
    factions = {
        int(row['guid']): get_race_faction(row.get('race'))
        for row in rows
    }

    visible_guids = []
    visible_names = []
    for bot_guid, bot_name in candidates:
        if factions.get(bot_guid) != player_faction:
            continue
        visible_guids.append(bot_guid)
        visible_names.append(bot_name)

    return visible_guids, visible_names


def _resolve_zone_context(extra_data):
    """Describe the zone captured by the General ingress hook."""
    zone_id = int(extra_data.get('zone_id', 0))
    zone_name = extra_data.get('zone_name', 'Unknown')
    zone_flavor = get_zone_flavor(zone_id) or ''
    zone_meta = build_zone_metadata(
        zone_name=(
            zone_name
            if zone_name != 'Unknown' else ''
        ),
        zone_flavor=zone_flavor,
        subzone_name='',
        subzone_lore='',
    )
    return {
        'zone_id': zone_id,
        'zone_name': zone_name,
        'zone_flavor': zone_flavor,
        'zone_meta': zone_meta,
    }


def _select_primary_bot(
    db, client, config, bot_guids, bot_names,
    player_name, player_message, mode,
    chat_hist="", thread_guid=0,
):
    """Pick the primary bot for a General reaction.

    Handles addressed-bot detection, conversation
    vs statement decision, and bot info lookup.

    Returns dict with bot1_guid, bot1_idx, bot1_name,
    bot1_race, bot1_class, bot1_class_id, bot1_level,
    bot1_traits, is_conversation.
    Returns None if no valid bot found.
    """
    conv_chance = int(config.get(
        'LLMChatter.GeneralChat.'
        'ConversationChance', 30
    ))
    is_conversation = (
        len(bot_guids) >= 2
        and random.randint(1, 100) <= conv_chance
    )

    addr_result = find_addressed_bot(
        player_message, bot_names,
        client=client, config=config,
        chat_history=chat_hist,
    )
    addressed = addr_result.get('bot')
    multi_addressed = bool(
        addr_result.get('multi_addressed')
    )
    brief_casual = bool(
        addr_result.get('brief_casual')
    )
    reply_optional = bool(
        addr_result.get('reply_optional')
    )
    if reply_optional or (brief_casual and not multi_addressed):
        is_conversation = False
    named = sum(1 for name in bot_names if name and re.search(
        r'\b' + re.escape(name.casefold()) + r'\b', (player_message or '').casefold()))
    if '?' in (player_message or '') and named < 2:
        # A question gets one answer; a second (and extended) bot reply to
        # "how do I get to Redridge?" or "anyone know...?" piles on in a
        # public channel. Only a question naming two bots invites both.
        is_conversation = False

    bot1_idx = None
    if addressed:
        for i, name in enumerate(bot_names):
            if name == addressed:
                bot1_idx = i
                break
    if bot1_idx is None and thread_guid:
        # Nobody named: the bot already talking with this player keeps the
        # conversation (chatter_social.thread_partner).
        for i, guid in enumerate(bot_guids):
            if int(guid) == int(thread_guid):
                bot1_idx = i
                break
    if bot1_idx is None:
        bot1_idx = random.randint(
            0, len(bot_guids) - 1
        )

    bot1_guid = int(bot_guids[bot1_idx])
    bot1_info = _get_bot_info(db, bot1_guid)
    if not bot1_info:
        return None

    return {
        'bot1_guid': bot1_guid,
        'bot1_idx': bot1_idx,
        'bot1_name': bot1_info['name'],
        'bot1_race': get_race_name(
            bot1_info['race']
        ),
        'bot1_class': get_class_name(
            bot1_info['class']
        ),
        'bot1_class_id': bot1_info['class'],
        'bot1_level': bot1_info['level'],
        'bot1_gender': get_gender_label(bot1_info['gender']),
        'bot1_traits': resolve_player_personality(
            bot1_info['name'], mode=get_chatter_mode(config), guid=bot1_guid)[0],
        'is_conversation': is_conversation,
        'brief_casual': brief_casual,
        'reply_optional': reply_optional,
    }


def _build_general_response_prompt(
    bot_name, bot_race, bot_class, bot_level,
    bot_gender,
    traits, player_name, player_message,
    zone_name, chat_history, mode,
    recent_messages=None, allow_action=True,
    link_context="",
    speaker_talent_context=None,
    target_talent_context=None,
    zone_flavor="",
    subzone_name="",
    subzone_lore="",
    brief_casual=False,
):
    """Build prompt for a bot responding to a
    player's General channel message.
    """
    is_rp = (mode == 'roleplay')
    if mode != 'roleplay':
        traits, _ = resolve_player_personality(bot_name, mode=mode)
    trait_str = ', '.join(traits)
    tone = pick_random_tone(mode)
    mood = pick_random_mood(mode)
    twist = maybe_get_creative_twist(
        chance=1.0, mode=mode
    ) if not brief_casual else None

    rp_context = ""
    if is_rp:
        ctx = build_race_class_context(
            bot_race, bot_class
        )
        if ctx:
            rp_context = f"\n{ctx}"

        profile = RACE_SPEECH_PROFILES.get(bot_race)
        if profile:
            fw = profile.get('flavor_words', [])
            flavor = ', '.join(
                random.sample(fw, min(3, len(fw)))
            )
            if flavor:
                rp_context += (
                    f"\nRace flavor words you might "
                    f"use: {flavor}"
                )

    if is_rp:
        style = (
            "Reply in-character. Stay natural and "
            "grounded. Don't break character."
        )
    else:
        style = build_player_chat_guidance(
            mode, 'general'
        )

    env_lines = (
        build_environmental_context_lines()
        if is_rp else []
    )

    identity = build_player_identity(
        bot_name,
        bot_race,
        bot_class,
        bot_level,
        bot_gender,
        mode,
    )
    prompt = (
        f"{identity}\n"
        f"Your personality: {trait_str}\n"
    )
    if speaker_talent_context:
        prompt += f"{speaker_talent_context}\n"
    if target_talent_context:
        prompt += f"{target_talent_context}\n"
    prompt += (
        f"Your tone: {tone}\n"
        f"Your mood: {mood}\n"
    )
    if twist:
        prompt += f"Creative twist: {twist}\n"

    address_hint = ""
    if is_rp and not brief_casual:
        address_hint = (
            f"- Address {player_name} by name "
            f"somewhere in your reply (not always "
            f"at the start)\n"
        )

    prompt += (
        f"{'You are' if is_rp else 'Your character is'} in {zone_name}."
    )
    if env_lines:
        prompt += "\n" + "\n".join(env_lines)
    if is_rp and zone_flavor:
        prompt += f"\nZone context: {zone_flavor}"
    if is_rp and subzone_lore:
        prompt += (
            f"\nCurrent subzone: {subzone_lore}"
        )
    elif subzone_name:
        prompt += f"\nSubzone: {subzone_name}"
    prompt += (
        f"{rp_context}\n"
        f"{chat_history}\n\n"
    )
    if link_context:
        prompt += f"{link_context}\n\n"
    prompt += (
        f"{player_name} just said in General "
        f"channel:\n"
        f"\"{player_message}\"\n\n"
        f"{style}\n\n"
        f"Reply in General channel.\n"
        + (
            "Length: 2-8 words, no more than 50 characters.\n"
            if brief_casual
            else f"{_pick_length_hint(mode)}\n"
        )
        +
        f"{build_conversational_scale_guidance(force_brief=brief_casual)}\n"
        f"Rules:\n"
        f"- No quotes, no emojis\n"
        f"- NEVER use brackets [] around creature, "
        f"NPC, zone, or faction names - write them "
        f"as plain text\n"
        f"- Respond to what {player_name} said\n"
        f"{address_hint}"
        f"- Reflect your personality traits\n"
        f"- Don't repeat what they said\n"
        f"- If there's chat history, stay "
        f"consistent with the conversation\n"
        f"- Keep it brief - this is General chat, "
        f"not a private conversation\n"
    )
    spices = pick_personality_spices(
        mode=mode, spice_count_override=_spice_count
    )
    if spices:
        prompt += (
            "\nBackground feelings (texture, "
            "not the topic): "
            + "; ".join(spices)
        )
    anti_rep = build_anti_repetition_context(
        recent_messages
    )
    if anti_rep:
        prompt += f"\n{anti_rep}"
    prompt = append_json_instruction(
        prompt, allow_action, skip_emote=True,
        skip_action_rng=True,
    )
    return prompt


def _build_general_followup_prompt(
    bot_name, bot_race, bot_class, bot_level,
    bot_gender,
    traits, first_bot_name, first_bot_response,
    player_name, player_message,
    zone_name, chat_history, mode,
    recent_messages=None, allow_action=True,
    link_context="",
    speaker_talent_context=None,
    target_talent_context=None,
    zone_flavor="",
    subzone_name="",
    subzone_lore="",
    brief_casual=False,
):
    """Build prompt for a 2nd bot following up
    on the 1st bot's reaction in General channel.
    """
    is_rp = (mode == 'roleplay')
    if mode != 'roleplay':
        traits, _ = resolve_player_personality(bot_name, mode=mode)
    trait_str = ', '.join(traits)
    tone = pick_random_tone(mode)
    mood = pick_random_mood(mode)

    rp_context = ""
    if is_rp:
        ctx = build_race_class_context(
            bot_race, bot_class
        )
        if ctx:
            rp_context = f"\n{ctx}"

        profile = RACE_SPEECH_PROFILES.get(bot_race)
        if profile:
            fw = profile.get('flavor_words', [])
            flavor = ', '.join(
                random.sample(fw, min(3, len(fw)))
            )
            if flavor:
                rp_context += (
                    f"\nRace flavor words you might "
                    f"use: {flavor}"
                )

    if is_rp:
        style = (
            "Reply in-character. Stay natural and "
            "grounded."
        )
    else:
        style = build_player_chat_guidance(
            mode, 'general'
        )

    # 40% chance to address someone by name
    address_hint = ""
    if not brief_casual and random.random() < 0.4:
        target = random.choice(
            [player_name, first_bot_name]
        )
        address_hint = (
            f"- You may address {target} by "
            f"name in your reply\n"
        )

    identity = build_player_identity(
        bot_name,
        bot_race,
        bot_class,
        bot_level,
        bot_gender,
        mode,
    )
    prompt = (
        f"{identity}\n"
        f"Your personality: {trait_str}\n"
    )
    if speaker_talent_context:
        prompt += f"{speaker_talent_context}\n"
    if target_talent_context:
        prompt += f"{target_talent_context}\n"
    prompt += (
        f"Your tone: {tone}\n"
        f"Your mood: {mood}\n"
        f"{'You are' if is_rp else 'Your character is'} in {zone_name}."
    )
    if is_rp and zone_flavor:
        prompt += f"\nZone context: {zone_flavor}"
    if is_rp and subzone_lore:
        prompt += (
            f"\nCurrent subzone: {subzone_lore}"
        )
    elif subzone_name:
        prompt += f"\nSubzone: {subzone_name}"
    prompt += (
        f"{rp_context}\n"
        f"{chat_history}\n\n"
    )
    if link_context:
        prompt += f"{link_context}\n\n"
    prompt += (
        f"{player_name} said in General channel:\n"
        f"\"{player_message}\"\n\n"
        f"Then {first_bot_name} responded:\n"
        f"\"{first_bot_response}\"\n\n"
        f"{style}\n"
        f"Add to the conversation - react to "
        f"{first_bot_name}'s response or add your "
        f"own take on what {player_name} said.\n"
        + (
            "Length: 2-8 words, no more than 50 characters.\n"
            if brief_casual
            else f"{_pick_length_hint(mode)}\n"
        )
        +
        f"{build_conversational_scale_guidance(force_brief=brief_casual)}\n"
        f"Rules:\n"
        f"- No quotes, no emojis\n"
        f"- NEVER use brackets [] around creature, "
        f"NPC, zone, or faction names - write them "
        f"as plain text\n"
        f"- Don't repeat what others said\n"
        f"{address_hint}"
        f"- Keep it brief - General channel\n"
        f"- Reflect your personality traits"
    )
    spices = pick_personality_spices(
        mode=mode, spice_count_override=_spice_count
    )
    if spices:
        prompt += (
            "\nBackground feelings (texture, "
            "not the topic): "
            + "; ".join(spices)
        )
    anti_rep = build_anti_repetition_context(
        recent_messages
    )
    if anti_rep:
        prompt += f"\n{anti_rep}"
    prompt = append_json_instruction(
        prompt, allow_action, skip_emote=True,
        skip_action_rng=True,
    )
    return prompt


def _skip_general(db, event_id, reason, **fields):
    """Mark a General player turn skipped with a content-free reason.

    Counted as ``skipped.social.<reason>`` and, with tracing on, one trace
    line; the evaluation log gets the decision. Never the player's text.
    """
    trace(event_id=event_id, surface='general', decision='silent', reason=reason, **fields)
    mark_event(db, event_id, 'skipped')
    return False


def process_general_player_msg_event(
    event, db, client, config
):
    """Handle a player_general_msg event.

    A real player said something in General channel.
    Pick 1-2 bots from the zone to respond.
    """
    event_id = event['id']
    extra_data = parse_extra_data(
        event.get('extra_data'),
        event_id,
        'player_general_msg'
    )

    if not extra_data:
        return _skip_general(db, event_id, 'no_extra_data')

    audience = extra_data.get('reactive_audience', '')
    if not audience.startswith('general:') or not extra_data.get('reactive_turn'):
        return _skip_general(db, event_id, 'unscoped_turn')

    player_name = extra_data.get(
        'player_name', 'someone'
    )
    player_message = extra_data.get(
        'player_message', ''
    )
    bot_guids = extra_data.get('bot_guids', [])
    bot_names = extra_data.get('bot_names', [])
    player_info = _get_bot_info(
        db, int(event.get('subject_guid') or 0)
    )
    player_faction = get_race_faction(
        player_info.get('race') if player_info else None
    )
    original_count = len(bot_guids)
    bot_guids, bot_names = (
        _filter_player_general_candidates(
            db,
            player_faction,
            bot_guids,
            bot_names,
        )
    )
    if len(bot_guids) != original_count:
        logger.info(
            "[GEN-FLOW] player-react faction filter | "
            "player=%s kept=%d/%d",
            player_name,
            len(bot_guids),
            original_count,
        )

    # Resolve zone from player's location
    zctx = _resolve_zone_context(extra_data)
    zone_id = zctx['zone_id']
    zone_name = zctx['zone_name']
    zone_flavor = zctx['zone_flavor']
    zone_meta = zctx['zone_meta']
    subzone_name = ''
    subzone_lore = ''

    if not zone_id or not player_message:
        return _skip_general(db, event_id, 'no_zone_or_message')

    # Parse and resolve WoW links in message
    link_context = ""
    raw_player_message = player_message
    player_message, link_context = (
        resolve_and_format_links(
            config, player_message
        )
    )

    if not bot_guids:
        return _skip_general(db, event_id, 'no_eligible_bots',
                             scores={'offered': original_count})

    try:
        mode = get_chatter_mode(config)

        history = recent_transcript(db, audience)
        if str(config.get('LLMChatter.Dialogue.Pipeline', '2')) == '2':
            # Chatter 2.0 social layer, before any addressed-bot model call.
            from chatter_social import decide_general
            social = decide_general(raw_player_message, history,
                                    int(event.get('subject_guid') or 0))
            if not social.respond:
                logger.info("[GEN-FLOW] player-react quiet: %s | player=%s",
                            social.reason, player_name)
                return _skip_general(db, event_id, social.reason)
        recent_msgs = [row['message'] for row in history if row['is_bot']]
        chat_hist = _format_general_history(history)

        # Pick primary bot and decide conv vs stmt
        from chatter_social import thread_partner
        thread_guid = thread_partner(history, int(event.get('subject_guid') or 0), raw_player_message,
                                     [int(g) for g in bot_guids])
        primary = _select_primary_bot(
            db, client, config, bot_guids,
            bot_names, player_name,
            player_message, mode,
            chat_hist=chat_hist, thread_guid=thread_guid,
        )
        if thread_guid and int(primary.get('bot1_guid') if primary else 0) == thread_guid:
            logger.info("[GEN-FLOW] continues_thread | player=%s bot=%s", player_name, thread_guid)
        if not primary:
            return _skip_general(db, event_id, 'speaker_info_missing')

        bot1_guid = primary['bot1_guid']
        bot1_idx = primary['bot1_idx']
        bot1_name = primary['bot1_name']
        # A player's question is addressed to whoever answers it: the
        # optional-chatter initiation odds (about 27% for an average bot)
        # silently dropped most General questions after the addressee call.
        named = bot1_name.casefold() in player_message.casefold()
        # A thread partner is being spoken to, just as if named.
        in_thread = bool(thread_guid) and int(bot1_guid) == int(thread_guid)
        if not willing_to_speak(bot1_name, bot1_guid, mode,
                                directly_addressed=named or in_thread or '?' in player_message):
            # An unaddressed question is for anyone in the zone: when the
            # randomly picked bot passes (about 1 in 4), ask the other
            # candidates in turn instead of leaving the player unanswered.
            # A bot the player named keeps its right to stay quiet.
            fallback = None
            if '?' in player_message and not named:
                others = [i for i in range(len(bot_guids)) if i != bot1_idx]
                random.shuffle(others)
                for index in others[:3]:
                    guid = int(bot_guids[index])
                    name = bot_names[index] if index < len(bot_names) else ''
                    if name and willing_to_speak(name, guid, mode, directly_addressed=True):
                        info = _get_bot_info(db, guid)
                        if info:
                            fallback = (index, guid, info)
                            break
            if fallback is None:
                return _skip_general(db, event_id, 'speaker_not_willing', bot_guid=bot1_guid)
            bot1_idx, bot1_guid, info = fallback
            bot1_name = info['name']
            primary.update(bot1_guid=bot1_guid, bot1_idx=bot1_idx, bot1_name=info['name'],
                           bot1_race=get_race_name(info['race']), bot1_class=get_class_name(info['class']),
                           bot1_class_id=info['class'], bot1_level=info['level'],
                           bot1_gender=get_gender_label(info['gender']),
                           bot1_traits=resolve_player_personality(info['name'], mode=mode, guid=bot1_guid)[0])
        bot1_race = primary['bot1_race']
        bot1_class = primary['bot1_class']
        bot1_class_id = primary['bot1_class_id']
        bot1_level = primary['bot1_level']
        bot1_gender = primary['bot1_gender']
        bot1_traits = primary['bot1_traits']
        is_conversation = primary['is_conversation']
        brief_casual = primary['brief_casual']
        reply_optional = primary['reply_optional']
        if not should_reply_to_optional_casual(
            config,
            {
                'brief_casual': brief_casual,
                'reply_optional': reply_optional,
            },
        ):
            logger.info(
                "[GEN-FLOW] player-react left unanswered "
                "after optional-casual RNG | player=%s",
                player_name,
            )
            return _skip_general(db, event_id, 'optional_casual_left', bot_guid=bot1_guid)

        # Talent context injection
        speaker_talent = None
        target_talent = None
        talent_chance = int(config.get(
            'LLMChatter.TalentInjectionChance',
            '40',
        ))
        if (
            talent_chance > 0
            and random.randint(1, 100)
            <= talent_chance
        ):
            speaker_talent = build_talent_context(
                db, bot1_guid,
                bot1_class_id,
                bot1_name,
                perspective='speaker',
            )
        if (
            talent_chance > 0
            and random.randint(1, 100)
            <= talent_chance
        ):
            pinfo = get_character_info_by_name(
                db, player_name,
            )
            if pinfo:
                target_talent = (
                    build_talent_context(
                        db, pinfo['guid'],
                        pinfo['class'],
                        player_name,
                        perspective='target',
                    )
                )

        # Build and send first bot prompt
        allow_action = (
            mode == 'roleplay'
            and not brief_casual
        )
        prompt1 = _build_general_response_prompt(
            bot1_name, bot1_race, bot1_class,
            bot1_level, bot1_gender, bot1_traits,
            player_name, player_message,
            zone_name, chat_hist, mode,
            recent_messages=recent_msgs,
            allow_action=allow_action,
            link_context=link_context,
            speaker_talent_context=speaker_talent,
            target_talent_context=target_talent,
            zone_flavor=zone_flavor,
            subzone_name=subzone_name,
            subzone_lore=subzone_lore,
            brief_casual=brief_casual,
        )
        # Chatter 2.0: verified public server-data facts for linked quests
        # and items. Never live state or private/party facts in General.
        if str(config.get('LLMChatter.Dialogue.Pipeline', '2')) == '2':
            from chatter_reply import event_deadline, with_public_knowledge
            prompt1, general_knowledge = with_public_knowledge(
                config, prompt1, raw_player_message, event_deadline(db, event_id), zone_id=zone_id,
                asker=player_name, speaker_guid=bot1_guid)
            if general_knowledge:
                zone_meta['knowledge'] = general_knowledge

        max_tokens = int(config.get(
            'LLMChatter.MaxTokens', 200
        ))
        if speaker_talent:
            zone_meta['speaker_talent'] = (
                speaker_talent
            )
        if target_talent:
            zone_meta['target_talent'] = (
                target_talent
            )
        # Like Party: no request when too little of the reply window remains
        # (a slow addressee call or a backlog already used it up).
        from chatter_reply import event_deadline
        deadline = event_deadline(db, event_id)
        response1 = call_llm(
            client, prompt1, config,
            max_tokens_override=max_tokens,
            context=(
                f"gen-msg:#{event_id}"
                f":{bot1_name}"
            ),
            label='general_player_msg',
            metadata=zone_meta,
            deadline=deadline,
        )

        if not response1:
            expired = deadline is not None and time.monotonic() >= deadline
            return _skip_general(db, event_id, 'deadline_expired' if expired else 'provider_no_response',
                                 bot_guid=bot1_guid)
        if deadline is not None and time.monotonic() >= deadline:
            # Generated after the event expired: the worldserver would refuse it.
            return _skip_general(db, event_id, 'deadline_expired', bot_guid=bot1_guid)

        parsed1 = parse_single_response(response1)
        if (parsed1.get('action')
                and not should_include_action()):
            parsed1['action'] = None
        msg1 = strip_speaker_prefix(
            parsed1['message'], bot1_name
        )
        msg1 = cleanup_message(
            msg1, action=parsed1.get('action')
        )
        if (
            brief_casual
            and not brief_casual_response_fits(msg1)
        ):
            repair_meta = dict(zone_meta)
            repair_meta['brief_casual_repair'] = True
            response1 = call_llm(
                client,
                build_brief_casual_repair_prompt(prompt1),
                config,
                max_tokens_override=max_tokens,
                context=f"gen-msg-brief-repair:{bot1_name}",
                label='general_player_msg',
                metadata=repair_meta,
            )
            parsed1 = parse_single_response(response1 or '')
            msg1 = strip_speaker_prefix(
                parsed1.get('message', ''), bot1_name
            )
            msg1 = cleanup_message(msg1)
        if not msg1:
            return _skip_general(db, event_id, 'empty_reply', bot_guid=bot1_guid,
                                 fallback=bool((zone_meta or {}).get('rejected')))
        if (
            brief_casual
            and not brief_casual_response_fits(msg1)
        ):
            return _skip_general(db, event_id, 'brief_casual_misfit', bot_guid=bot1_guid)
        msg1 = shorten_chat_message(msg1)


        # Queue first bot's message — responsive
        # since player is waiting for a reply.
        # Skip zone gap: the player asked a direct
        # question and is actively waiting. Cap at
        # 5s so the reply feels conversational.
        from chatter_reply import reactive_delay
        delay1 = min(reactive_delay(msg1, config, prev_message_length=len(player_message)), 5.0)
        conv_label = "conv" if is_conversation else "stmt"
        logger.info(
            "[GEN-FLOW] player-react %s | "
            "bot=%s delay=%.1fs seq=0",
            conv_label, bot1_name, delay1,
        )
        # General channel: skip emotes
        # (proximity-based, not visible
        #  to zone-wide recipients)
        insert_chat_message(
            db, bot1_guid, bot1_name, msg1,
            channel='general',
            delay_seconds=delay1,
            event_id=event_id,
            sequence=0,
            delivery_reason="player_general_msg",
        )
        trace(event_id=event_id, surface='general', outcome='queued', bot_guid=bot1_guid)
        maybe_queue_group_general_reaction(
            db, config,
            bot1_guid, bot1_name, msg1,
            zone_id, int(event.get('map_id') or 0),
            source_event_id=event_id,
            source_sequence=0,
            source_delay_seconds=delay1,
        )


        # Conversation mode: second bot follows up
        if is_conversation:
            try:
                followup = _general_followup(
                    db, client, config,
                    event_id, zone_id, zone_name,
                    bot_guids, bot1_idx, bot1_guid,
                    bot1_name, msg1,
                    player_name, player_message,
                    mode, delay1,
                    recent_msgs=recent_msgs,
                    allow_action=allow_action,
                    link_context=link_context,
                    speaker_talent_context=(
                        speaker_talent
                    ),
                    target_talent_context=(
                        target_talent
                    ),
                    zone_flavor=zone_flavor,
                    subzone_name=subzone_name,
                    subzone_lore=subzone_lore,
                    brief_casual=brief_casual,
                    zone_meta=zone_meta,
                    faction=player_faction,
                    audience=audience,
                )
                # Extended conversation chance
                if (
                    followup
                    and _extended_conv_chance > 0
                    and random.randint(1, 100)
                    <= _extended_conv_chance
                ):
                    try:
                        _general_extended_conversation(
                            db, client, config,
                            event_id, zone_id,
                            zone_name,
                            bot_guids,
                            bot1_guid, bot1_name,
                            bot1_traits,
                            msg1,
                            followup['bot2_guid'],
                            followup['bot2_name'],
                            followup['bot2_traits'],
                            followup['bot2_response'],
                            player_name,
                            player_message,
                            mode,
                            followup['delay2'],
                            recent_msgs=recent_msgs,
                            allow_action=allow_action,
                            link_context=link_context,
                            speaker_talent_context=(
                                speaker_talent
                            ),
                            target_talent_context=(
                                target_talent
                            ),
                            zone_flavor=zone_flavor,
                            subzone_name=subzone_name,
                            subzone_lore=subzone_lore,
                            zone_meta=zone_meta,
                            faction=player_faction,
                            audience=audience,
                        )
                    except Exception as e3:
                        logger.error(
                            "[GEN] extended conv "
                            "failed event=%s: %s",
                            event_id, e3,
                            exc_info=True
                        )
            except Exception as e2:
                logger.error(
                    "[GEN] followup failed "
                    "event=%s: %s",
                    event_id, e2,
                    exc_info=True
                )

        mark_event(db, event_id, 'completed')
        return True

    except Exception:
        fail_event(
            db, event_id,
            'player_general_msg', 'handler error',
        )
        return False


def _general_followup(
    db, client, config,
    event_id, zone_id, zone_name,
    bot_guids, bot1_idx, bot1_guid,
    bot1_name, bot1_response,
    player_name, player_message,
    mode, delay1,
    recent_msgs=None,
    allow_action=True,
    link_context="",
    speaker_talent_context=None,
    target_talent_context=None,
    zone_flavor="",
    subzone_name="",
    subzone_lore="",
    zone_meta=None,
    brief_casual=False,
    faction="",
    audience="",
):
    """Generate a second bot's followup response
    in General channel conversation mode.
    """
    # Pick a different bot
    other_guids = [
        int(g) for i, g in enumerate(bot_guids)
        if i != bot1_idx
    ]
    if not other_guids:
        return

    bot2_guid = random.choice(other_guids)
    bot2_info = _get_bot_info(db, bot2_guid)
    if not bot2_info:
        return

    bot2_name = bot2_info['name']
    if not willing_to_speak(bot2_name, bot2_guid, mode):
        return
    bot2_race = get_race_name(bot2_info['race'])
    bot2_class = get_class_name(bot2_info['class'])
    bot2_level = bot2_info['level']
    bot2_gender = get_gender_label(bot2_info['gender'])
    bot2_traits = resolve_player_personality(
        bot2_name, mode=get_chatter_mode(config), guid=bot2_guid)[0]

    # Recompute speaker talent for bot2
    bot2_speaker_talent = None
    talent_chance = int(config.get(
        'LLMChatter.TalentInjectionChance',
        '40',
    ))
    if (
        talent_chance > 0
        and random.randint(1, 100)
        <= talent_chance
    ):
        bot2_speaker_talent = build_talent_context(
            db, bot2_guid,
            bot2_info['class'],
            bot2_name,
            perspective='speaker',
        )

    # Get updated history (includes first response)
    history = recent_transcript(db, audience)
    chat_hist = _format_general_history(history)

    prompt2 = _build_general_followup_prompt(
        bot2_name, bot2_race, bot2_class,
        bot2_level, bot2_gender, bot2_traits,
        bot1_name, bot1_response,
        player_name, player_message,
        zone_name, chat_hist, mode,
        recent_messages=recent_msgs,
        allow_action=allow_action,
        link_context=link_context,
        speaker_talent_context=(
            bot2_speaker_talent
        ),
        target_talent_context=(
            target_talent_context
        ),
        zone_flavor=zone_flavor,
        subzone_name=subzone_name,
        subzone_lore=subzone_lore,
        brief_casual=brief_casual,
    )

    max_tokens = int(config.get(
        'LLMChatter.MaxTokens', 200
    ))
    if zone_meta is None:
        zone_meta = {}
    if bot2_speaker_talent:
        zone_meta['speaker_talent'] = (
            bot2_speaker_talent
        )
    if target_talent_context:
        zone_meta['target_talent'] = (
            target_talent_context
        )
    response2 = call_llm(
        client, prompt2, config,
        max_tokens_override=max_tokens,
        context=f"gen-followup:{bot2_name}",
        label='general_followup',
        metadata=zone_meta,
    )
    if not response2:
        return

    parsed2 = parse_single_response(response2)
    if (parsed2.get('action')
            and not should_include_action()):
        parsed2['action'] = None
    msg2 = strip_speaker_prefix(
        parsed2['message'], bot2_name
    )
    msg2 = cleanup_message(
        msg2, action=parsed2.get('action')
    )
    if (
        brief_casual
        and not brief_casual_response_fits(msg2)
    ):
        repair_meta = dict(zone_meta)
        repair_meta['brief_casual_repair'] = True
        response2 = call_llm(
            client,
            build_brief_casual_repair_prompt(prompt2),
            config,
            max_tokens_override=max_tokens,
            context=f"gen-followup-brief-repair:{bot2_name}",
            label='general_followup',
            metadata=repair_meta,
        )
        parsed2 = parse_single_response(response2 or '')
        msg2 = strip_speaker_prefix(
            parsed2.get('message', ''), bot2_name
        )
        msg2 = cleanup_message(msg2)
    if not msg2:
        return
    if (
        brief_casual
        and not brief_casual_response_fits(msg2)
    ):
        return
    msg2 = shorten_chat_message(msg2)


    # Stagger: first bot delay + responsive gap
    delay2 = delay1 + random.randint(2, 5)

    logger.info(
        "[GEN-FLOW] player-react followup | "
        "bot=%s delay=%.1fs seq=1 (gap=%.1fs)",
        bot2_name, delay2, delay2 - delay1,
    )
    # General channel: skip emotes
    insert_chat_message(
        db, bot2_guid, bot2_name, msg2,
        channel='general',
        delay_seconds=delay2,
        event_id=event_id,
        sequence=1,
        delivery_reason="player_general_msg",
    )
    maybe_queue_group_general_reaction(
        db, config,
        bot2_guid, bot2_name, msg2,
        zone_id, 0,
        source_event_id=event_id,
        source_sequence=1,
        source_delay_seconds=delay2,
    )

    # Keep later automated chatter behind this
    # player-driven exchange without shortening an
    # existing reservation from another producer.
    _extend_zone_delivery_window(zone_id, delay2)

    # Store in General chat history

    return {
        'bot2_guid': bot2_guid,
        'bot2_name': bot2_name,
        'bot2_traits': bot2_traits,
        'bot2_response': msg2,
        'delay2': delay2,
    }


def _build_general_continuation_prompt(
    bot_name, bot_race, bot_class, bot_level,
    bot_gender,
    traits, conversation_thread,
    zone_name, chat_history, mode,
    recent_messages=None, allow_action=True,
    remaining_messages=3, link_context="",
    speaker_talent_context=None,
    target_talent_context=None,
    zone_flavor="",
    subzone_name="",
    subzone_lore="",
):
    """Build prompt for a continuation message in
    an extended General channel conversation.

    conversation_thread is a list of dicts:
      [{'name': str, 'message': str, 'is_bot': bool}]
    """
    is_rp = (mode == 'roleplay')
    if mode != 'roleplay':
        traits, _ = resolve_player_personality(bot_name, mode=mode)
    trait_str = ', '.join(traits)
    tone = pick_random_tone(mode)
    mood = pick_random_mood(mode)

    rp_context = ""
    if is_rp:
        ctx = build_race_class_context(
            bot_race, bot_class
        )
        if ctx:
            rp_context = f"\n{ctx}"

        profile = RACE_SPEECH_PROFILES.get(bot_race)
        if profile:
            fw = profile.get('flavor_words', [])
            flavor = ', '.join(
                random.sample(fw, min(3, len(fw)))
            )
            if flavor:
                rp_context += (
                    f"\nRace flavor words you might "
                    f"use: {flavor}"
                )

    if is_rp:
        style = (
            "Reply in-character. Stay natural and "
            "grounded."
        )
    else:
        style = build_player_chat_guidance(
            mode, 'general'
        )

    # Format the conversation thread
    thread_lines = []
    for entry in conversation_thread:
        tag = "" if entry['is_bot'] else " (player)"
        thread_lines.append(
            f"  {entry['name']}{tag}: "
            f"{entry['message']}"
        )
    thread_text = "\n".join(thread_lines)

    # Pick someone to maybe address by name
    other_names = list(set(
        e['name'] for e in conversation_thread
        if e['name'] != bot_name
    ))
    address_hint = ""
    if other_names and random.random() < 0.4:
        target = random.choice(other_names)
        address_hint = (
            f"- You may address {target} by "
            f"name in your reply\n"
        )

    identity = build_player_identity(
        bot_name,
        bot_race,
        bot_class,
        bot_level,
        bot_gender,
        mode,
    )
    prompt = (
        f"{identity}\n"
        f"Your personality: {trait_str}\n"
    )
    if speaker_talent_context:
        prompt += f"{speaker_talent_context}\n"
    if target_talent_context:
        prompt += f"{target_talent_context}\n"
    prompt += (
        f"Your tone: {tone}\n"
        f"Your mood: {mood}\n"
        f"{'You are' if is_rp else 'Your character is'} in {zone_name}."
    )
    if is_rp and zone_flavor:
        prompt += f"\nZone context: {zone_flavor}"
    if is_rp and subzone_lore:
        prompt += (
            f"\nCurrent subzone: {subzone_lore}"
        )
    elif subzone_name:
        prompt += f"\nSubzone: {subzone_name}"
    prompt += (
        f"{rp_context}\n"
        f"{chat_history}\n\n"
    )
    if link_context:
        prompt += f"{link_context}\n\n"
    prompt += (
        f"A conversation is happening in "
        f"General channel:\n"
        f"{thread_text}\n\n"
        f"{style}\n"
        f"Continue the conversation naturally. "
        f"React to what was just said or add "
        f"your own perspective.\n"
        f"{_pick_length_hint(mode)}\n"
        f"{build_conversational_scale_guidance()}\n"
        f"Rules:\n"
        f"- No quotes, no emojis\n"
        f"- NEVER use brackets [] around creature, "
        f"NPC, zone, or faction names - write them "
        f"as plain text\n"
        f"- Don't repeat what others said\n"
        f"{address_hint}"
        f"- Keep it brief - General channel\n"
        f"- Reflect your personality traits"
    )
    if remaining_messages <= 2:
        prompt += (
            f"\n- The conversation should feel "
            f"like it's winding down naturally"
        )
    spices = pick_personality_spices(
        mode=mode, spice_count_override=_spice_count
    )
    if spices:
        prompt += (
            "\nBackground feelings (texture, "
            "not the topic): "
            + "; ".join(spices)
        )
    anti_rep = build_anti_repetition_context(
        recent_messages
    )
    if anti_rep:
        prompt += f"\n{anti_rep}"
    prompt = append_json_instruction(
        prompt, allow_action, skip_emote=True,
        skip_action_rng=True,
    )
    return prompt


def _general_extended_conversation(
    db, client, config,
    event_id, zone_id, zone_name,
    bot_guids,
    bot1_guid, bot1_name, bot1_traits,
    bot1_response,
    bot2_guid, bot2_name, bot2_traits,
    bot2_response,
    player_name, player_message,
    mode, last_delay,
    recent_msgs=None,
    allow_action=True,
    link_context="",
    speaker_talent_context=None,
    target_talent_context=None,
    zone_flavor="",
    subzone_name="",
    subzone_lore="",
    zone_meta=None,
    faction="",
    audience="",
):
    """Generate additional messages beyond the
    initial 2-message conversation in General
    channel. Bots alternate with diminishing
    continuation chance.
    """
    # Diminishing chances per additional message
    continuation_chances = [70, 50, 30]

    # Build conversation thread so far
    thread = [
        {
            'name': player_name,
            'message': player_message,
            'is_bot': False,
        },
        {
            'name': bot1_name,
            'message': bot1_response,
            'is_bot': True,
        },
        {
            'name': bot2_name,
            'message': bot2_response,
            'is_bot': True,
        },
    ]

    # Participating bots: bot1 and bot2 always,
    # optionally a 3rd joins
    participants = [
        {
            'guid': bot1_guid,
            'name': bot1_name,
            'traits': bot1_traits,
        },
        {
            'guid': bot2_guid,
            'name': bot2_name,
            'traits': bot2_traits,
        },
    ]

    # Maybe add a 3rd bot (50% chance if available)
    other_guids = [
        int(g) for i, g in enumerate(bot_guids)
        if int(g) not in (bot1_guid, bot2_guid)
    ]
    if other_guids and random.random() < 0.5:
        bot3_guid = random.choice(other_guids)
        bot3_info = _get_bot_info(db, bot3_guid)
        if bot3_info:
            participants.append({
                'guid': bot3_guid,
                'name': bot3_info['name'],
                'traits': resolve_player_personality(
                    bot3_info['name'], mode=get_chatter_mode(config), guid=bot3_guid)[0],
            })

    # Track who spoke last to avoid repeats
    last_speaker_guid = bot2_guid
    # Messages sent so far (bot1 + bot2 = 2)
    msg_count = 2
    current_delay = last_delay
    max_msgs = _extended_max_messages

    max_tokens = int(config.get(
        'LLMChatter.MaxTokens', 200
    ))

    # cont_turn tracks how many continuation
    # RNG rolls we've made (0-indexed).
    # First continuation (turn 0) is guaranteed.
    cont_turn = 0

    while msg_count < max_msgs:
        # First extra message is guaranteed;
        # subsequent ones use diminishing chance
        if cont_turn > 0:
            chance_idx = min(
                cont_turn - 1,
                len(continuation_chances) - 1,
            )
            roll = random.randint(1, 100)
            if roll > continuation_chances[chance_idx]:
                break

        # Pick next speaker (not the last one)
        eligible = [
            p for p in participants
            if p['guid'] != last_speaker_guid
        ]
        if not eligible:
            break
        speaker = random.choice(eligible)
        if not willing_to_speak(speaker['name'], speaker['guid'], mode):
            break

        # Fetch bot info for prompt
        sp_info = _get_bot_info(
            db, speaker['guid']
        )
        if not sp_info:
            participants = [
                p for p in participants
                if p['guid'] != speaker['guid']
            ]
            # Don't consume a turn — retry
            continue

        sp_race = get_race_name(sp_info['race'])
        sp_class = get_class_name(sp_info['class'])
        sp_level = sp_info['level']
        sp_gender = get_gender_label(sp_info['gender'])

        # Recompute speaker talent for this bot
        sp_speaker_talent = None
        talent_chance = int(config.get(
            'LLMChatter.TalentInjectionChance',
            '40',
        ))
        if (
            talent_chance > 0
            and random.randint(1, 100)
            <= talent_chance
        ):
            sp_speaker_talent = (
                build_talent_context(
                    db, speaker['guid'],
                    sp_info['class'],
                    speaker['name'],
                    perspective='speaker',
                )
            )

        # Get updated history
        history = recent_transcript(db, audience)
        chat_hist = _format_general_history(history)

        # remaining after this message is sent
        remaining = max_msgs - (msg_count + 1)
        prompt = _build_general_continuation_prompt(
            speaker['name'], sp_race, sp_class,
            sp_level, sp_gender, speaker['traits'],
            thread, zone_name, chat_hist, mode,
            recent_messages=recent_msgs,
            allow_action=allow_action,
            remaining_messages=remaining,
            link_context=link_context,
            speaker_talent_context=(
                sp_speaker_talent
            ),
            target_talent_context=(
                target_talent_context
            ),
            zone_flavor=zone_flavor,
            subzone_name=subzone_name,
            subzone_lore=subzone_lore,
        )

        if zone_meta is None:
            zone_meta = {}
        if sp_speaker_talent:
            zone_meta['speaker_talent'] = (
                sp_speaker_talent
            )
        else:
            zone_meta.pop(
                'speaker_talent', None
            )
        if target_talent_context:
            zone_meta['target_talent'] = (
                target_talent_context
            )
        response = call_llm(
            client, prompt, config,
            max_tokens_override=max_tokens,
            context=(
                f"gen-extended:{speaker['name']}"
            ),
            label='general_conv',
            metadata=zone_meta,
        )
        if not response:
            break

        parsed = parse_single_response(response)
        if (parsed.get('action')
                and not should_include_action()):
            parsed['action'] = None
        msg = strip_speaker_prefix(
            parsed['message'], speaker['name']
        )
        msg = cleanup_message(
            msg, action=parsed.get('action')
        )
        if not msg:
            break
        msg = shorten_chat_message(msg)

        msg_count += 1
        prev_delay = current_delay
        current_delay += random.randint(2, 5)

        logger.info(
            "[GEN-FLOW] extended conv | "
            "bot=%s delay=%.1fs seq=%d "
            "(gap=%.1fs)",
            speaker['name'], current_delay,
            msg_count - 1,
            current_delay - prev_delay,
        )
        insert_chat_message(
            db, speaker['guid'],
            speaker['name'], msg,
            channel='general',
            delay_seconds=current_delay,
            event_id=event_id,
            sequence=msg_count - 1,
            delivery_reason="player_general_msg",
        )
        _extend_zone_delivery_window(
            zone_id, current_delay
        )
        maybe_queue_group_general_reaction(
            db, config,
            speaker['guid'], speaker['name'], msg,
            zone_id, 0,
            source_event_id=event_id,
            source_sequence=msg_count - 1,
            source_delay_seconds=current_delay,
        )


        # Update thread and last speaker
        thread.append({
            'name': speaker['name'],
            'message': msg,
            'is_bot': True,
        })
        last_speaker_guid = speaker['guid']
        cont_turn += 1

