"""Evaluation-log failures are visible: quoted paths work, real failures fail the healthcheck and preflight."""

import json
from pathlib import Path
import sys

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import chatter_evallog as ev  # noqa: E402
import chatter_healthcheck as hc  # noqa: E402
import rollout_report as rr  # noqa: E402

FIXTURE = HERE / 'fixtures' / 'evallog_rollout'


@pytest.fixture(autouse=True)
def _reset():
    yield
    ev.shutdown()
    ev.configure({'LLMChatter.EvalLog.Enable': '0'})


def conf(directory, enable='1'):
    return {'LLMChatter.EvalLog.Enable': enable, 'LLMChatter.EvalLog.Dir': directory,
            'LLMChatter.EvalLog.Compress': '0'}


@pytest.mark.parametrize('wrap', ['"{}"', "'{}'", '{}', '  "{}"  '])
def test_quoted_and_unquoted_paths_with_spaces_are_used_verbatim(tmp_path, wrap):
    target = tmp_path / 'eval logs with spaces'
    ev.configure(conf(wrap.format(str(target))))
    assert ev.status()['state'] == 'active' and ev.enabled()
    assert Path(ev.status()['directory']) == target and target.is_dir()
    assert ev.config_dir(conf(wrap.format(str(target)))) == str(target)


def test_reproduces_the_staging_failure_mode_before_normalisation(tmp_path):
    # What the gate saw: the literal quotes reached mkdir. Unquoting is now applied first.
    raw = f'"{tmp_path / "gate eval"}"'
    assert ev._unquote(raw) == str(tmp_path / 'gate eval')
    assert ev._unquote('"unbalanced') == '"unbalanced' and ev._unquote('"') == '"'


def test_genuine_initialisation_failure_is_reported_not_silent(tmp_path, caplog):
    blocker = tmp_path / 'not-a-dir'
    blocker.write_text('x', encoding='utf-8')
    with caplog.at_level('ERROR'):
        ev.configure(conf(str(blocker / 'eval')))
    st = ev.status()
    assert st['requested'] and st['state'] == 'failed' and st['error'] and not ev.enabled()
    assert ev.stats()['state'] == 'failed'
    assert any('NOT WRITING' in r.getMessage() for r in caplog.records)
    assert ev.remind_if_failed(now=10_000.0) is True and ev.remind_if_failed(now=10_001.0) is False
    result = hc._check_eval_log(conf(str(blocker / 'eval')))
    assert result['status'] == 'fail' and 'not writable' in result['message']
    assert hc.has_critical_failure([result])


def test_deliberately_disabled_logging_stays_quiet(tmp_path, caplog):
    with caplog.at_level('ERROR'):
        ev.configure(conf(str(tmp_path / 'x'), enable='0'))
    assert ev.status() == {'requested': False, 'state': 'disabled', 'error': '', 'directory': ''}
    assert not caplog.records and ev.remind_if_failed(now=10_000.0) is False
    assert hc._check_eval_log(conf(str(tmp_path / 'x'), enable='0'))['status'] == 'skip'


def test_healthcheck_passes_a_quoted_writable_directory(tmp_path):
    result = hc._check_eval_log(conf(f'"{tmp_path / "with space"}"'))
    assert result['status'] == 'pass' and not (tmp_path / 'with space' / '.healthcheck-probe').exists()


def test_run_all_checks_includes_the_eval_log(monkeypatch):
    monkeypatch.setattr(hc, '_check_database', lambda config: hc._result('database', 'db', 'skip', 'x'))
    monkeypatch.setattr(hc, '_check_tables', lambda config, ok: hc._result('tables', 't', 'skip', 'x'))
    ids = [r['id'] for r in hc.run_all_checks({'LLMChatter.EvalLog.Enable': '0'}, do_llm_probe=False)]
    assert 'eval_log' in ids


def test_preflight_requires_a_linked_generation(tmp_path, capsys):
    assert rr.main(['--dir', str(FIXTURE), '--until', '2026-11-28T21:00:00+00:00', '--require-linked']) == 0
    assert 'PREFLIGHT OK' in capsys.readouterr().out
    empty = tmp_path / 'empty'
    empty.mkdir()
    (empty / 'chatter-eval-20261128.jsonl').write_text(
        json.dumps({'type': 'session', 'v': 2, 'ts': '2026-11-28T20:00:00+00:00'}) + '\n', encoding='utf-8')
    assert rr.main(['--dir', str(empty), '--require-linked']) == 3
    assert 'PREFLIGHT FAILED' in capsys.readouterr().out
