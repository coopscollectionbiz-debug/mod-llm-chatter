"""Party turn-taking: a queued reply is dropped only when a newer human line resolves the question.

Frozen cases (tools/tests/fixtures/party_resolution_cases.json) cover a direct
human answer, an unrelated aside, an ambiguous interjection and the documented
limits; no intervening message is covered by the history tests below. The C++
delivery policy and the Python decision mirror are checked against the same
cases, and source contracts keep General and Guild on their own rules.
"""

import json
from pathlib import Path
import subprocess
import sys

import pytest

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent))
sys.path.insert(0, str(TESTS))

from chatter_social import decide_party, line_resolves, party_superseded, shape_line  # noqa: E402

CASES = json.loads((TESTS / 'fixtures' / 'party_resolution_cases.json').read_text(encoding='utf-8'))['cases']
SRC = TESTS.parents[1] / 'src'


def _resolves(case):
    return line_resolves(shape_line(case['pending']), 7, shape_line(case['later']), 7 if case['same_speaker'] else 8)


@pytest.mark.parametrize('case', CASES, ids=[c['id'] for c in CASES])
def test_frozen_case(case):
    assert _resolves(case) is case['expect'], case


def test_every_required_kind_is_frozen():
    kinds = {c['kind'] for c in CASES}
    assert {'direct_answer', 'unrelated_aside', 'ambiguous_interjection'} <= kinds


def test_cpp_policy_matches_python_on_every_case(tmp_path):
    from test_chatter2_cpp_policy import build
    exe, result = build(TESTS / 'cpp' / 'party_resolution_probe.cpp', tmp_path)
    if result is None:
        pytest.skip('no C++ compiler available')
    assert result.returncode == 0, result.stdout + result.stderr
    stdin = ''.join(f"{c['pending']}\t{c['later']}\t{1 if c['same_speaker'] else 0}\n" for c in CASES)
    run = subprocess.run([str(exe)], input=stdin, capture_output=True, text=True)
    got = run.stdout.split()
    assert got == ['1' if c['expect'] else '0' for c in CASES], list(zip([c['id'] for c in CASES], got))


def _line(guid, message, is_bot=False):
    return {'speaker_guid': guid, 'message': message, 'is_bot': is_bot}


Q = 'mybot you good to pull the next pack g001?'


def test_no_intervening_message_keeps_reply():
    assert party_superseded([_line(7, Q)], 7, Q) == ''
    # A bot line after the question is not a human interruption.
    assert party_superseded([_line(7, Q), _line(99, 'on it', True)], 7, Q) == ''


def test_history_answer_aside_and_interjection():
    assert party_superseded([_line(7, Q), _line(8, "yeah he's full, go g001")], 7, Q) == 'answered_by_human'
    assert party_superseded([_line(7, Q), _line(8, 'brb getting food g001')], 7, Q) == ''
    assert party_superseded([_line(7, Q), _line(8, 'hmm')], 7, Q) == ''
    # Answer after an aside still resolves it.
    assert party_superseded([_line(7, Q), _line(8, 'brb'), _line(9, 'yep go')], 7, Q) == 'answered_by_human'


def test_non_question_turn_keeps_content_blind_rule():
    assert party_superseded([_line(7, 'nice pull'), _line(8, 'brb')], 7, 'nice pull') == 'conversation_moved_on'


def test_decide_party_stays_silent_only_when_answered():
    bots = [{'bot_guid': 99, 'bot_name': 'Mybot', 'role': 'tank'}]
    answered = decide_party(Q, bots, history=[_line(7, Q), _line(8, "yeah he's full, go g001")], player_guid=7)
    assert not answered.respond and answered.reason == 'answered_by_human'
    aside = decide_party(Q, bots, history=[_line(7, Q), _line(8, 'brb getting food g001')], player_guid=7)
    assert aside.respond


# -- delivery source contracts --------------------------------------------------

def _text(name):
    return (SRC / name).read_text(encoding='utf-8')


def _party_branch():
    text = _text('LLMChatterDelivery.cpp')
    start = text.index('else if (reactiveParty)')
    return text[start:text.index('SendPartyMessageInstant(bot, group, processedMessage', start)]


def test_party_delivery_uses_resolution_before_deadline_check():
    branch = _party_branch()
    assert 'PartyReplyDropReason(row.reactiveAudience, row.reactiveTurn)' in branch
    assert 'ReactiveTurnSuperseded' not in branch
    # Expiry is still checked after the policy, immediately before the send.
    assert branch.rstrip().endswith('if (!withinDeadline())\n                return DeliveryOutcome::Expired;') \
        or branch.replace('\r\n', '\n').rstrip().endswith(
            'if (!withinDeadline())\n                return DeliveryOutcome::Expired;')


def test_general_delivery_uses_the_same_resolution_rule_guild_stays_content_blind():
    text = _text('LLMChatterDelivery.cpp').replace('\r\n', '\n')
    general = text[text.index('Channel* destination = nullptr;'):text.index('destination->Say(bot->GetGUID()')]
    assert 'ReactiveReplyDropReason(row.reactiveAudience, row.reactiveTurn)' in general
    assert 'ReactiveTurnSuperseded' not in general
    assert general.index('ReactiveReplyDropReason') < general.index('withinDeadline()')
    assert 'guild_superseded_by_human' in _text('LLMChatterGuild.cpp')


def test_party_turn_shape_is_registered_without_storing_text():
    combat = _text('LLMChatterGroupCombat.cpp')
    assert 'RegisterPartyReactiveTurn(audience, turn, playerGuid, safeMsg);' in combat
    shared = _text('LLMChatterShared.cpp').replace('\r\n', '\n')
    record = shared[shared.index('struct PartyTurnRecord'):shared.index('constexpr size_t PartyLinesPerAudience')]
    assert 'message' not in record and 'std::string text' not in record
    policy = _text('LLMChatterDeliveryPolicy.h').replace('\r\n', '\n')
    shape = policy[policy.index('struct PartyLineShape'):policy.index('inline uint32_t PartyWordHash')]
    assert 'std::string ' not in shape   # hashes and flags only
    # Bounded state: per-audience ring and map caps.
    assert 'PartyLinesPerAudience = 16' in shared and 'PartyTurns.size() > 4096' in shared
