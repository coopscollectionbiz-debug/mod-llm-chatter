"""Chat-line unslop: AI writing tells removed from bot chat and prompts."""

from pathlib import Path
import sys

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))

import chatter_surfaces as surfaces  # noqa: E402
import chatter_unslop as unslop  # noqa: E402
from chatter_shared import PromptParts  # noqa: E402

ON = {'LLMChatter.Dialogue.Pipeline': '2', 'LLMChatter.Surfaces.Enable': '1', 'LLMChatter.ChatterMode': 'normal'}
LINK = '|cffffffff|Hitem:2589:0:0:0|h[Linen Cloth — Bundle]|h|r'


@pytest.fixture(autouse=True)
def engine_on():
    surfaces.configure(ON)
    yield
    surfaces.configure({'LLMChatter.Surfaces.Enable': '0'})


@pytest.mark.parametrize('raw,expected', [
    ('Certainly! The Deadmines is fun — lots of loot.', 'The Deadmines is fun, lots of loot.'),
    ('stay close, i’ll keep you up.', "stay close, i'll keep you up."),
    ('need mana sec - drinking', 'need mana sec, drinking'),
    ('wait -- adds', 'wait, adds'),
    ('In order to get there, take the boat. Let me know if you need help!', 'To get there, take the boat.'),
    ('It is worth noting that the boss enrages at 20%', 'The boss enrages at 20%'),
    ('we utilized the bridge', 'we used the bridge'),
    ('Of course, follow me', 'follow me'),
    ('lol', 'lol'),
    ('ok', 'ok'),
    ('2-3 more pulls', '2-3 more pulls'),          # hyphen inside words is not a dash
    ('rez pls - ty', 'rez pls, ty'),
    ('he said “nope”…', 'he said "nope"...'),
])
def test_clean(raw, expected):
    assert unslop.clean(raw)[0] == expected


def test_links_are_never_modified():
    line = f'anyone selling {LINK} — need 20'
    cleaned, _ = unslop.clean(line)
    assert LINK in cleaned and cleaned.endswith(', need 20')


def test_never_empties_a_line():
    assert unslop.clean('Certainly!')[0] == 'Certainly!'
    assert unslop.clean('Let me know if you need help')[0] == 'Let me know if you need help'


@pytest.mark.parametrize('line,reason', [
    ('As an AI I cannot say.', 'assistant_tell'),
    ('how can I help you today', 'assistant_tell'),
    ("you're absolutely right, lets go", 'assistant_tell'),
    ('This zone is a testament to the vibrant spirit of Azeroth.', 'ai_style_tells'),
    ('we must delve into this crucial dungeon', 'ai_style_tells'),
    ('not just a raid, but a journey', ''),            # one soft tell: kept
    ('crucial pull, focus', ''),
    ('nice drop, gz', ''),
    ('realm first maybe lol', ''),                      # WoW vocabulary is not a tell
])
def test_verdict(line, reason):
    assert unslop.verdict(line) == reason


def test_process_line_respects_switches():
    assert unslop.process_line('Certainly! lets go — now')[0] == 'lets go, now'
    surfaces.configure({**ON, 'LLMChatter.Unslop.Enable': '0'})
    assert unslop.process_line('Certainly! lets go — now') == ('Certainly! lets go — now', '', [])
    surfaces.configure({**ON, 'LLMChatter.Dialogue.Pipeline': '1'})  # rollback: legacy text exactly
    assert unslop.process_line('As an AI, sure')[1] == ''
    surfaces.configure({**ON, 'LLMChatter.Unslop.RejectSoftTells': '0'})
    assert unslop.process_line('a vibrant testament')[1] == ''
    assert unslop.process_line('as an AI, no')[1] == 'assistant_tell'


def test_prompts_lose_dashes_and_gain_style_rule():
    prompt = surfaces.apply(PromptParts(f'Speak as a player — one line. Item {LINK}', 'Reply as JSON.'),
                            'reaction_combat', ON)
    assert '—' not in prompt.user_prompt.replace(LINK, '') and LINK in prompt.user_prompt
    assert prompt.system_prompt.rstrip().endswith(unslop.STYLE_RULE)
    assert '—' not in unslop.STYLE_RULE


def test_insert_cleans_and_rejects(monkeypatch):
    """insert_chat_message stores the cleaned line and refuses assistant-voice lines."""
    import chatter_db
    from unittest.mock import MagicMock
    db = MagicMock()
    cursor = db.cursor.return_value
    cursor.lastrowid = 7
    monkeypatch.setattr(chatter_db, 'has_claim_column', lambda _db: True)
    assert chatter_db.insert_chat_message(db, 1, 'Aldric', 'Certainly! on my way — 2 min', channel='general')
    params = cursor.execute.call_args[0][1]
    assert 'on my way, 2 min' in params  # opener stripped, casing kept
    cursor.execute.reset_mock()
    with surfaces.dispatch_context(None, {'event_type': 'proximity_conversation',
                                          'extra_data': {'zone_id': 1, 'area_id': 2}}):
        assert chatter_db.insert_chat_message(db, 1, 'Aldric', 'As an AI I enjoy this', channel='say') is None
        # The opener failed, so the rest of that conversation is dropped too.
        assert chatter_db.insert_chat_message(db, 2, 'Bryn', 'agreed', channel='say', sequence=1) is None
    assert not cursor.execute.called
