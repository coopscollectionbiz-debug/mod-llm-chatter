"""General channel: answer versus aside, skip accounting and ingress counters.

- Frozen cases (fixtures/general_resolution_cases.json): the Party rule applied
  to General questions, checked in Python and in the C++ probe.
- decide_general before generation, and the worldserver at delivery
  (source contracts): a question survives an unrelated aside.
- Every silent exit of the General handler records a content-free reason.
- The ambient/RSS hold still keys off human recency only, so a direct reply
  that survives an aside does not reopen the channel.
"""

import json
from pathlib import Path
import re
import subprocess
import sys

import pytest

TESTS = Path(__file__).resolve().parent
TOOLS = TESTS.parent
SRC = TESTS.parents[1] / 'src'
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(TESTS))

from chatter_social import decide_general, line_resolves, shape_line  # noqa: E402

CASES = json.loads((TESTS / 'fixtures' / 'general_resolution_cases.json').read_text(encoding='utf-8'))['cases']


def _src(name):
    return (SRC / name).read_text(encoding='utf-8').replace('\r\n', '\n')


@pytest.mark.parametrize('case', CASES, ids=[c['id'] for c in CASES])
def test_frozen_general_case(case):
    got = line_resolves(shape_line(case['pending']), 7, shape_line(case['later']), 7 if case['same_speaker'] else 8)
    assert got is case['expect'], case


def test_required_general_kinds_are_frozen():
    ids = {c['id'] for c in CASES}
    assert {'topical_aside_shared_keyword', 'limit_answer_without_question_words',
            'limit_no_led_aside_after_polar'} <= ids


def test_cpp_probe_agrees_on_general_cases(tmp_path):
    from test_chatter2_cpp_policy import build
    exe, result = build(TESTS / 'cpp' / 'party_resolution_probe.cpp', tmp_path)
    if result is None:
        pytest.skip('no C++ compiler available')
    assert result.returncode == 0, result.stdout + result.stderr
    stdin = ''.join(f"{c['pending']}\t{c['later']}\t{1 if c['same_speaker'] else 0}\n" for c in CASES)
    got = subprocess.run([str(exe)], input=stdin, capture_output=True, text=True).stdout.split()
    assert got == ['1' if c['expect'] else '0' for c in CASES]


def _line(guid, message, is_bot=False):
    return {'speaker_guid': guid, 'message': message, 'is_bot': is_bot}


Q = 'anyone you good to pull the next pack g401?'


@pytest.mark.parametrize('later,respond,reason', [
    (None, True, 'general_turn'),
    ("yeah he's full, go g401", False, 'answered_by_human'),
    ('brb getting food g401', True, 'general_turn'),
    ('hmm', True, 'general_turn'),
])
def test_decide_general_before_generation(later, respond, reason):
    history = [_line(5, Q)] + ([_line(6, later)] if later else [])
    decision = decide_general(Q, history, 5)
    assert decision.respond is respond and decision.reason == reason


def test_general_delivery_and_ingress_contracts():
    delivery = _src('LLMChatterDelivery.cpp')
    general = delivery[delivery.index('Channel* destination = nullptr;'):delivery.index('destination->Say(bot->GetGUID()')]
    assert general.index('ReactiveReplyDropReason') < general.index('withinDeadline()')
    player = _src('LLMChatterPlayer.cpp')
    hook = player[player.index('bool OnPlayerCanUseChat('):player.index('void OnPlayerUpdate(')]
    # Every human line is stored (and shaped) before the cooldown and chance gates ...
    assert hook.index('StoreReactiveChat(audience, player, false, safeMsg);') < hook.index('_generalChatCooldownsMutex')
    assert hook.count('StoreReactiveChat(') == 1
    # ... the question's shape is registered with its turn ...
    assert 'RegisterPartyReactiveTurn(audience, turn, player->GetGUID().GetCounter(), safeMsg);' in hook
    # ... and every gate counts a content-free reason.
    for reason in ('Prefix', 'Cooldown', 'Chance', 'NoBots', 'Queued', 'NotSpeakable', 'Addon'):
        assert f'CountGeneralIngress(GeneralIngress::{reason})' in hook
    shared = _src('LLMChatterShared.cpp')
    assert 'audience.rfind("general:", 0) == 0' in shared
    assert 'general_ingress=[{}]' in delivery


def test_ambient_hold_still_keys_on_human_recency_only():
    delivery = _src('LLMChatterDelivery.cpp')
    hold = delivery[delivery.index('// Bot-initiated General lines'):delivery.index('"general_ambient_audience_busy"')]
    assert 'ReactiveHumanSpokeWithin(' in hold
    shared = _src('LLMChatterShared.cpp')
    store = shared[shared.index('void StoreReactiveChat('):shared.index('void SendPartyMessageInstant(')]
    assert 'if (!isBot)' in store   # a bot reply never refreshes the human-activity clock


def test_every_general_handler_exit_records_a_reason():
    text = (TOOLS / 'chatter_general.py').read_text(encoding='utf-8')
    body = text[text.index('def process_general_player_msg_event('):]
    body = body[:body.index('\ndef ')]
    # No bare skip left: each one goes through _skip_general(reason).
    assert "mark_event(db, event_id, 'skipped')" not in body
    reasons = set(re.findall(r"_skip_general\(db, event_id, '([a-z_]+)'", body))
    assert {'no_eligible_bots', 'speaker_not_willing', 'deadline_expired', 'empty_reply'} <= reasons
    assert "'deadline_expired' if expired else 'provider_no_response'" in body
    assert 'deadline=deadline,' in body   # the General model call carries the event deadline
    assert "outcome='queued'" in body


def test_skip_reason_is_content_free(monkeypatch):
    import chatter_general
    seen = []
    monkeypatch.setattr(chatter_general, 'trace', lambda **f: seen.append(f))
    monkeypatch.setattr(chatter_general, 'mark_event', lambda db, eid, status: seen.append(status))
    assert chatter_general._skip_general(None, 42, 'empty_reply', bot_guid=7) is False
    assert seen[0] == {'event_id': 42, 'surface': 'general', 'decision': 'silent', 'reason': 'empty_reply',
                       'bot_guid': 7}
    assert seen[1] == 'skipped'
