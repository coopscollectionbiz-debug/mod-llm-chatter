"""Party command collisions decided by the sender's Playerbots authority.

One case table, two implementations: chatter_group._is_playerbot_command (Python)
and LLMChatterCommandPolicy::CommandKeepsChatterOut (C++ header). The C++ party
ingress computes the authority with PlayerbotSecurity::LevelFor and sends it in
the event as ``command_authority``; without it the old rule applies.
"""

from pathlib import Path
import json
import os
import shutil
import subprocess
import sys

import pytest

TESTS = Path(__file__).resolve().parent
MODULE = TESTS.parents[1]
SRC = MODULE / 'src'
sys.path.insert(0, str(TESTS.parent))
sys.path.insert(0, str(TESTS))

import chatter_group  # noqa: E402
from chatter_social import decide_party  # noqa: E402

CASES = json.loads((TESTS / 'data' / 'command_authority_cases.json').read_text(encoding='utf-8'))['cases']


@pytest.mark.parametrize('case', CASES, ids=[f"{c['authority']}:{c['text'][:30]}" for c in CASES])
def test_python_rule(case):
    assert chatter_group._is_playerbot_command(case['text'], case['authority']) is case['keeps_out']


def test_missing_authority_keeps_the_old_rule():
    for case in CASES:
        assert chatter_group._is_playerbot_command(case['text']) is chatter_group._is_playerbot_command_word(case['text'])


def test_social_layer_uses_the_authority():
    bots = [{'bot_guid': 7, 'bot_name': 'Thrall', 'role': 'tank'}]
    assert decide_party('help me with this quest', bots, command_authority=2).reason == 'playerbot_command'
    assert decide_party('help me with this quest', bots, command_authority=0).reason != 'playerbot_command'


def test_source_contract():
    hook = (SRC / 'LLMChatterGroupCombat.cpp').read_text(encoding='utf-8')
    assert 'LevelFor(sender, nullptr, false)' in hook
    assert 'CommandKeepsChatterOut(commandAuthority, lowerMsg)' in hook
    assert '"\\"command_authority\\":"' in hook


def test_cpp_rule_matches_table(tmp_path):
    source = TESTS / 'cpp' / 'test_command_authority.cpp'
    exe = tmp_path / ('auth.exe' if os.name == 'nt' else 'auth')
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
    stdin = ''.join(f"{c['authority']}\t{int(c['keeps_out'])}\t{int(chatter_group._is_playerbot_command_word(c['text']))}"
                    f"\t{c['text']}\n" for c in CASES)
    run = subprocess.run([str(exe)], input=stdin, capture_output=True, text=True)
    assert run.returncode == 0, run.stdout
    assert f'all {len(CASES)} authority cases passed' in run.stdout
