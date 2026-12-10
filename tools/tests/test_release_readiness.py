"""Release-readiness fixes (2026-11-29): General speaker eligibility, guild human replies.

General: delivery sends a reply on the asker's channel, joins a bot that is not
listed there, then requires Channel::CanSpeak (the channel's own member list and
mute flag). The selector used the bot's own channel list only, so it could offer
a bot the channel did not have; delivery then refused it as
reactive_speaker_cannot_use_channel (staging: listed_before=1). The selector now
applies delivery's rule to the asker's channel, and a stale list entry is
dropped and re-joined when the bot's zone General is ensured.
"""

from pathlib import Path
import re

SRC = Path(__file__).resolve().parents[2] / 'src'
PLAYER = (SRC / 'LLMChatterPlayer.cpp').read_text(encoding='utf-8')
SHARED = (SRC / 'LLMChatterShared.cpp').read_text(encoding='utf-8')
DELIVERY = (SRC / 'LLMChatterDelivery.cpp').read_text(encoding='utf-8')
GUILD = (SRC / 'LLMChatterGuild.cpp').read_text(encoding='utf-8')


def test_selector_applies_the_delivery_rule_to_the_askers_channel():
    i = PLAYER.index('[channel](Player* b) {')
    body = PLAYER[i:i + 500]
    assert 'CanSpeakInGeneralChannel(b)' in body
    assert re.search(r'LLMChatterChannelCompat::IsInChannel\(b, channel\)\s*'
                     r'&& !LLMChatterChannelCompat::CanSpeakOrUnknown\(\s*channel, '
                     r'b->GetGUID\(\)\)', body)
    # Delivery still joins an unlisted bot, then checks (the final check is unchanged).
    send = DELIVERY[DELIVERY.index('bool const listedBefore = LLMChatterChannelCompat::IsInChannel(bot, destination);'):]
    assert 'destination->JoinChannel(bot, "");' in send[:200]
    assert 'dropReasonOut = "reactive_speaker_cannot_use_channel";' in send[:1200]


def test_zone_general_check_uses_channel_membership():
    body = SHARED[SHARED.index('bool CanSpeakInGeneralChannel(Player* bot)'):]
    assert 'LLMChatterChannelCompat::CanSpeakOrUnknown(\n                channel, bot->GetGUID())' in body[:2200]


def test_stale_channel_list_entry_is_rejoined():
    body = PLAYER[PLAYER.index('Channel* EnsureBotInChatChannel('):PLAYER.index('void EnsureBotInGeneralChannel(')]
    repair = body[body.index('if (joinChan)'):]
    assert repair.index('bot->LeftChannel(joinChan);') < repair.index('joinChan->JoinChannel(bot, "");')


def test_unusable_speakers_are_counted():
    assert '"speaker_unavailable"' in SHARED
    assert 'CountGeneralIngress(GeneralIngress::SpeakerUnavailable);' in PLAYER


def test_guild_human_reply_is_part_of_the_human_exchange():
    body = GUILD[GUILD.index('bool GuildHumanAnswerTurn('):]
    assert 'speakerGuid != open.asker && !shape.question' in body
    assert 'now - open.askedAt <= GuildHumanReplySeconds' in body
    assert 'constexpr time_t GuildHumanReplySeconds = 30;' in GUILD


WORLD = (SRC / 'LLMChatterWorld.cpp').read_text(encoding='utf-8')


def test_missing_event_table_cannot_abort_the_worldserver():
    # AzerothCore aborts on errno 1146; the mirror writes nothing until a startup
    # check finds the table, and event hooks before OnStartup are skipped.
    assert 'static bool _activeEventMirror = false;' in WORLD
    mirror = WORLD[WORLD.index('static void MirrorActiveGameEvent('):]
    assert mirror.index('if (!_activeEventMirror') < mirror.index('CharacterDatabase.Execute(')
    heartbeat = WORLD[WORLD.index('static void HeartbeatActiveGameEvents('):]
    assert heartbeat.index('!_activeEventMirror') < heartbeat.index('CharacterDatabase.Execute(')
    snapshot = WORLD[WORLD.index('static void SnapshotActiveGameEvents()'):]
    assert snapshot.index('InitActiveEventMirror();') < snapshot.index('BeginTransaction()')
    assert "SHOW TABLES LIKE 'llm_chatter_active_events'" in WORLD


def test_new_drop_reasons_are_categorised():
    import sys
    sys.path.insert(0, str(SRC.parent / 'tools'))
    import rollout_report
    assert rollout_report.INTENTIONAL['say_turn_hold'] == 'recent_human_activity'
    assert rollout_report.INTENTIONAL['npc_speech_disabled'] == 'feature_disabled'
