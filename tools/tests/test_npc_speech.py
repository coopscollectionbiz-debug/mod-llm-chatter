"""NPC speech is off by default (LLMChatter.NPCSpeech.Enable = 0).

NPCs cost model tokens only as speakers. With the setting off, the C++ server
collects no NPC candidates (so no NPC /say reply, ambient scene line, emote
reaction or extra reactor is generated), forces boss dialogue and NPC emote
verbal reactions off at config load, and drops any queued msay/myell row at
delivery. NPC emote mirroring (an animation) and bots gossiping about NPCs are
bot-side or model-free and stay.
"""

from pathlib import Path
import re

MODULE = Path(__file__).resolve().parents[2]
SRC = MODULE / 'src'
CONFIG = (SRC / 'LLMChatterConfig.cpp').read_text(encoding='utf-8')
PROXIMITY = (SRC / 'LLMChatterProximity.cpp').read_text(encoding='utf-8')
DELIVERY = (SRC / 'LLMChatterDelivery.cpp').read_text(encoding='utf-8')


def _conf_value(path, key):
    found = re.findall(rf'(?m)^{re.escape(key)}\s*=\s*(\S+)', path.read_text(encoding='utf-8'))
    return found


def test_default_is_off_everywhere():
    assert re.search(r'"LLMChatter\.NPCSpeech\.Enable", false\)', CONFIG)
    assert _conf_value(MODULE / 'conf' / 'mod_llm_chatter.conf.dist', 'LLMChatter.NPCSpeech.Enable') == ['0']
    preset = MODULE / 'conf' / 'presets' / 'mod_ll_chatter_quieter.conf.dist'
    assert _conf_value(preset, 'LLMChatter.NPCSpeech.Enable') == ['0']


def test_setting_is_read_before_the_settings_it_overrides():
    read = CONFIG.index('"LLMChatter.NPCSpeech.Enable"')
    assert read < CONFIG.index('"EnableBossDialogue"')
    assert read < CONFIG.index('"NPCVerbalReactionChance"')
    boss = CONFIG[CONFIG.index('_proxBossDialogueEnable =\n'):CONFIG.index('"EnableBossDialogue"')]
    assert '_npcSpeechEnable' in boss
    verbal = CONFIG[CONFIG.index('_emoteNPCVerbalReactionChance =\n'):CONFIG.index('"NPCVerbalReactionChance"')]
    assert '_npcSpeechEnable' in verbal


def test_no_npc_is_ever_a_speaker_candidate():
    start = PROXIMITY.index('void CollectNearbyNPCs(')
    body = PROXIMITY[start:PROXIMITY.index('Cell::VisitObjects', start)]
    assert 'if (!sLLMChatterConfig->_npcSpeechEnable)\n        return;' in body
    # Every NPC speaker path goes through the collector.
    assert 'candidate.isNPC = true;' in PROXIMITY[start:]
    assert PROXIMITY.count('candidate.isNPC = true;') == 1


def test_queued_npc_rows_are_dropped():
    assert 'dropReason = "npc_speech_disabled";' in DELIVERY
    gate = DELIVERY[DELIVERY.index('dropReason = "npc_speech_disabled";') - 300:]
    assert '(channel == "msay" || channel == "myell")' in gate[:300]
    assert '!sLLMChatterConfig->_npcSpeechEnable' in gate[:300]
