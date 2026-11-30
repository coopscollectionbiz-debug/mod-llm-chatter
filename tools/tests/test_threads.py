"""Conversation threads (2026-11-30): keep talking with one bot, others join when relevant.

A thread is the bot that most recently answered this player, within 90 s,
across other people's lines in between (chatter_social.thread_partner). It
keeps the player's unnamed lines in Party, General and Guild. Another bot takes
a line only when it is clearly the one to answer it: named, the role asked for,
the bot that can actually see what is asked about, or anyone when the line
addresses the whole group. One reply per line, as before.
"""

from datetime import datetime, timedelta
from pathlib import Path
import sys

TESTS = Path(__file__).resolve().parent
TOOLS = TESTS.parent
SRC = TOOLS.parent / 'src'
sys.path.insert(0, str(TOOLS))

from chatter_social import continues_conversation, decide_party, thread_partner  # noqa: E402

T0 = datetime(2026, 11, 30, 2, 0, 0)
ME, OTHER = 101, 202
SELWYN, BRAKKA = {'bot_guid': 7, 'bot_name': 'Selwyn', 'role': 'healer'}, {'bot_guid': 8, 'bot_name': 'Brakka',
                                                                            'role': 'tank'}
BOTS = [SELWYN, BRAKKA]


def line(guid, text, seconds, bot=False, name=''):
    return {'speaker_guid': guid, 'is_bot': bot, 'message': text, 'created_at': T0 + timedelta(seconds=seconds),
            'speaker_name': name}


def test_partner_survives_other_lines_in_between():
    history = [line(ME, 'selwyn what are you making?', 0), line(7, 'bandages, want some?', 4, True),
               line(OTHER, 'pulling next', 20), line(8, 'on it', 22, True),
               line(ME, 'sure, a stack would be great', 30)]
    assert thread_partner(history, ME, 'sure, a stack would be great', [7, 8]) == 7


def test_partner_expires_and_group_lines_open_nothing():
    history = [line(ME, 'selwyn what are you making?', 0), line(7, 'bandages, want some?', 4, True),
               line(ME, 'sure, a stack would be great', 200)]
    assert thread_partner(history, ME, 'sure, a stack would be great', [7, 8]) == 0
    fresh = history[:2] + [line(ME, 'anyone know where the bank is?', 10)]
    assert thread_partner(fresh, ME, 'anyone know where the bank is?', [7, 8]) == 0


def test_partner_is_per_player():
    history = [line(ME, 'selwyn hi', 0), line(7, 'hey', 3, True), line(OTHER, 'brakka hi', 5),
               line(8, 'yo', 7, True), line(ME, 'how was the run earlier?', 12)]
    assert thread_partner(history, ME, 'how was the run earlier?', [7, 8]) == 7
    history.append(line(OTHER, 'did you get the drop?', 14))
    assert thread_partner(history, OTHER, 'did you get the drop?', [7, 8]) == 8


def test_party_statement_continues_the_thread():
    history = [line(ME, 'selwyn how was the run?', 0), line(7, 'rough, that last pull nearly wiped us', 4, True),
               line(ME, 'haha yeah that pull was rough', 15)]
    decision = decide_party('haha yeah that pull was rough', BOTS, (), history, ME)
    assert decision.respond and decision.bot is SELWYN and decision.reason == 'continues_thread'
    # Without a thread the same statement still selects nobody.
    alone = [line(ME, 'haha yeah that was rough', 15)]
    assert not decide_party('haha yeah that was rough', BOTS, (), alone, ME).respond


def test_party_acknowledgements_and_human_replies_stay_quiet():
    history = [line(ME, 'selwyn how was the run?', 0), line(7, 'rough', 4, True), line(ME, 'thx', 10)]
    assert not decide_party('thx', BOTS, (), history, ME).respond
    history = [line(ME, 'selwyn how was the run?', 0), line(7, 'rough', 4, True),
               line(OTHER, 'i almost died lol', 8), line(ME, 'yeah same here honestly', 10)]
    assert not decide_party('yeah same here honestly', BOTS, ('Jessa',), history, ME).respond   # human exchange
    assert not continues_conversation('jessa nice one', ('Jessa',))


def test_named_and_role_lines_hand_the_line_over():
    history = [line(ME, 'selwyn how was the run?', 0), line(7, 'rough', 4, True)]
    named = history + [line(ME, 'brakka you ok?', 10)]
    assert decide_party('brakka you ok?', BOTS, (), named, ME).bot is BRAKKA
    role = history + [line(ME, 'can the tank grab the adds next time?', 10)]
    decision = decide_party('can the tank grab the adds next time?', BOTS, (), role, ME)
    assert decision.bot is BRAKKA and decision.reason != 'continues_thread'
    # Selwyn (the healer) keeps a healer question.
    heal = history + [line(ME, 'got enough mana for one more?', 10)]
    assert decide_party('got enough mana for one more?', BOTS, (), heal, ME).bot is SELWYN


def test_general_and_guild_use_the_thread_and_cpp_skips_the_roll():
    general = (TOOLS / 'chatter_general.py').read_text(encoding='utf-8')
    assert 'thread_guid = thread_partner(history,' in general
    assert 'directly_addressed=named or in_thread or' in general
    guild = (TOOLS / 'chatter_guild_player.py').read_text(encoding='utf-8')
    assert 'partner = thread_partner(recent, player_guid, player_message,' in guild
    assert 'SELECT id, speaker_guid, speaker_name, is_bot' in guild
    assert 'if not in_thread and not should_reply_to_optional_casual(config, addressed):' in guild
    assert "if (in_thread and responder['name'] == partner_name) or willing_to_speak(" in guild
    assert 'if in_thread or reply_optional or (brief_casual and not multi_addressed):' in guild
    player = (SRC / 'LLMChatterPlayer.cpp').read_text(encoding='utf-8')
    assert 'bool const inThread = ReactiveThreadOpen(' in player
    assert 'uint32 chance = (clearQuestion || inThread)' in player
    assert 'if (!inThread && it != _generalChatCooldowns.end()' in player
    assert 'constexpr uint32 GeneralThreadSeconds = 90;' in player
    delivery = (SRC / 'LLMChatterDelivery.cpp').read_text(encoding='utf-8')
    assert 'NoteReactiveThread(row.reactiveAudience, eventSubjectGuid);' in delivery
