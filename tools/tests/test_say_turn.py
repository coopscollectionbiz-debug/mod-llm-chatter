"""/say turns: one responder per player question (pass 4).

The routing lives in C++ (src/LLMChatterProximity.cpp, policy in the header
src/LLMChatterSayTurnPolicy.h). The case table is executed against the header,
and the call sites are pinned by source contracts: a question routed to a named
or unaddressed speaker queues one speaker, a question naming an unavailable
Playerbot queues nothing, and ambient proximity chatter anchored on the asker
is held at scan time and at delivery while the turn is open.
"""

from pathlib import Path
import json
import os
import re
import shutil
import subprocess
import sys

import pytest

TESTS = Path(__file__).resolve().parent
MODULE = TESTS.parents[1]
SRC = MODULE / 'src'
sys.path.insert(0, str(TESTS))

CASES = json.loads((TESTS / 'data' / 'say_turn_cases.json').read_text(encoding='utf-8'))['cases']
PROXIMITY = (SRC / 'LLMChatterProximity.cpp').read_text(encoding='utf-8')
DELIVERY = (SRC / 'LLMChatterDelivery.cpp').read_text(encoding='utf-8')


def _function(source, signature):
    start = source.index(signature)
    depth = 0
    body = source.index('{', start)
    for i in range(body, len(source)):
        if source[i] == '{':
            depth += 1
        elif source[i] == '}':
            depth -= 1
            if not depth:
                return source[start:i + 1]
    raise AssertionError(signature)


def test_cpp_policy_matches_table(tmp_path):
    source = TESTS / 'cpp' / 'test_say_turn.cpp'
    exe = tmp_path / ('sayturn.exe' if os.name == 'nt' else 'sayturn')
    gnu = os.environ.get('LLMCHATTER_CXX') or shutil.which('g++') or shutil.which('clang++')
    if gnu:
        result = subprocess.run([gnu, '-std=c++17', '-Wall', '-Wextra', '-Werror', f'-I{SRC}', str(source), '-o', str(exe)],
                                capture_output=True, text=True)
    else:
        from test_delivery_performance import _find_msvc
        vcvars = _find_msvc() if os.name == 'nt' else None
        if not vcvars:
            pytest.skip('no C++ compiler available')
        script = tmp_path / 'build.bat'
        script.write_text('@echo off\r\n' f'call "{vcvars}" >nul\r\n'
                          f'cl /nologo /EHsc /std:c++17 /W4 /WX /I"{SRC}" "{source}" /Fe"{exe}" '
                          f'/Fo"{tmp_path}\\\\"\r\n', encoding='utf-8')
        result = subprocess.run(['cmd', '/c', str(script)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    stdin = ''.join(f"{int(c['question'])}\t{c['lead']}\t{c['text']}\n" for c in CASES)
    run = subprocess.run([str(exe)], input=stdin, capture_output=True, text=True)
    assert run.returncode == 0, run.stdout
    assert f'all {len(CASES) + 8} say turn cases passed' in run.stdout


def test_directed_question_queues_one_speaker():
    body = _function(PROXIMITY, 'DirectedSayResult QueueDirectedPlayerSayProximityEvent(')
    single = body.index('SayTurnRoute::SingleSpeaker')
    extras = body.index('SelectDirectedReactors')
    # The single-speaker branch returns before any extra reactor is chosen.
    assert single < extras
    branch = body[single:extras]
    assert '"proximity_player_say"' in branch and 'return DirectedSayResult::Queued;' in branch
    assert 'OpenSayQuestionTurn(player);' in branch
    assert re.search(r'speakers,\s*candidates,\s*1,', branch)


def test_unavailable_named_bot_suppresses_the_question():
    body = _function(PROXIMITY, 'DirectedSayResult QueueDirectedPlayerSayProximityEvent(')
    check = body.index('NamesUnavailablePlayerbot(player, safeMsg)')
    assert check < body.index('if (!directed)\n')
    assert 'SayTurnCount::SuppressedUnavailableBot' in body
    helper = _function(PROXIMITY, 'bool NamesUnavailablePlayerbot(')
    # Party bots and an online bot named first; in-memory lookups only.
    assert 'GetFirstMember' in helper and 'FindPlayerByName' in helper
    assert 'Query' not in helper and 'Database' not in helper


def test_unaddressed_question_gets_no_conversation():
    body = _function(PROXIMITY, 'void HandleProximityPlayerSayNewScene(')
    assert re.search(r'bool wantsConversation =\s*!question', body)
    assert 'OpenSayQuestionTurn(player);' in body
    say = _function(PROXIMITY, 'void HandleProximityPlayerSay(')
    assert 'HandleProximityPlayerSayNewScene(\n            player, safeMsg, question);' in say
    assert 'SayTurnCount::QuestionSceneReply' in say


def test_ambient_chatter_is_held_for_the_asker():
    scan = _function(PROXIMITY, 'void MaybeQueueProximityScene(')
    assert scan.index('IsSayQuestionTurnOpen(') < scan.index('ComputeEffectiveChance')
    assert 'dropReason = "say_turn_hold";' in DELIVERY
    held = DELIVERY[DELIVERY.index('dropReason = "anchor_player_invalid";'):DELIVERY.index('dropReason = "say_turn_hold";')]
    assert 'eventType == "proximity_say"' in held and 'eventType == "proximity_conversation"' in held
    assert 'IsProximitySayTurnHeld(playerGuid)' in held
    # The player's own turns (directed, unaddressed, scene replies, emotes) are never held.
    for kind in ('proximity_player_say', 'proximity_player_conversation', 'proximity_reply', 'proximity_player_emote'):
        assert kind not in held


def test_hold_is_scoped_and_bounded():
    opener = _function(PROXIMITY, 'void OpenSayQuestionTurn(')
    assert 'GetGUID().GetCounter()' in opener          # one asker, not the area
    assert '_proxDirectedExpirySeconds' in opener       # bounded by the reply lifetime
    assert 'erase' in opener                            # expired holds are evicted
    # The player's own question paths never consult the hold, so a second
    # question right after the first still gets its own reply opportunity.
    for signature in ('DirectedSayResult QueueDirectedPlayerSayProximityEvent(',
                      'void HandleProximityPlayerSayNewScene('):
        assert 'IsSayQuestionTurnOpen' not in _function(PROXIMITY, signature)


def test_counters_carry_no_text():
    assert 'say_turn=[{}]' in DELIVERY
    names = re.search(r'SayTurnCountNames\[\] = \{(.*?)\};', PROXIMITY, re.S).group(1)
    assert 'question_directed' in names and 'ambient_held_delivery' in names
    summary = _function(PROXIMITY, 'std::string ProximitySayTurnSummaryAndReset(')
    assert 'safeMsg' not in summary and 'GetName' not in summary


def test_scene_reply_event_json_is_closed():
    """The proximity_reply event JSON closed its last string without a quote, so
    MySQL rejected every insert (errno 3140, JSON column) and a player's reply
    to an ongoing /say scene was silently lost (staging, pass 4)."""
    say = _function(PROXIMITY, 'void HandleProximityPlayerSay(')
    built = say[say.index('std::string json = std::string("{")'):say.index('QueueChatterEvent(\n        "proximity_reply"')]
    assert '"\\",\\"responder_qualification\\":\\""' in built
    assert built.rstrip().endswith('+ "\\"}";')
