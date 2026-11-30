"""The blind review packet holds no key material (built from staging replay outputs when present)."""

import json
from pathlib import Path
import sys

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE / 'integration'))

import build_review_packet as brp  # noqa: E402

LOGS = Path('C:/WHE-Staging/Chatter2/logs')


def test_leak_check_catches_key_terms():
    keys = [{'window': 'party_tank_addressed'}]
    assert brp.leaks('Brakka: yeah, pulling now', keys) == []
    assert brp.leaks('rev bbd41c6 (gpt-6-luna)', keys) == ['bbd41c6', 'gpt', 'luna']
    assert brp.leaks('see party_tank_addressed', keys) == ['party_tank_addressed']


@pytest.mark.skipif(not (LOGS / 'replay' / 'holdout').exists(), reason='staging replay outputs not present')
def test_packet_is_blind_and_complete(tmp_path):
    items = brp.build(LOGS, 1128)
    keys = [k for _, k in items]
    packet = brp.render([i for i, _ in items])
    assert 20 <= len(items) <= 30
    assert brp.leaks(packet, keys) == []
    pairs = [k['pair'] for k in keys if k['pair']]
    assert len(set(pairs)) >= 5 and all(pairs.count(p) == 2 for p in set(pairs))
    assert not any('whisper' in k['window'] for k in keys)
    surfaces = {i['surface'].split(' ')[0] for i, _ in items}
    assert {'Party', 'Raid', 'Guild', 'General'} <= surfaces
    assert 'n/o' in packet and 'READY FOR REVIEW' in packet
    # Text shown to the reviewer comes only from lines the players saw.
    for k in keys:
        for hidden in k.get('not_shown') or []:
            if hidden.get('text'):
                assert hidden['text'] not in packet
    assert brp.validate(packet, [i['id'] for i, _ in items], [k['item'] for k in keys]) == []


def test_validate_flags_incomplete_windows():
    good = '## R01\n\n- Bot line timing: n/a\n\n```\n   +0.0s  A: hi   <- trigger\n```\n\nNo bot sent a line in this window.\n'
    assert brp.validate(good, ['R01'], ['R01']) == []
    assert brp.validate(good.replace('<- trigger', ''), ['R01'], ['R01']) == ['R01: no trigger']
    assert brp.validate(good.replace('No bot sent a line in this window.', ''), ['R01'], ['R01']) == \
        ['R01: needs visible dialogue or explicit silence']
    assert brp.validate(good.rstrip('\n')[:-60], ['R01'], ['R01'])            # truncated window
    assert brp.validate(good, ['R01', 'R02'], ['R01']) == ['item ids differ between packet, response sheet and key']


RELEASE = HERE.parents[1] / 'release-review'


@pytest.mark.skipif(not (RELEASE / 'reviewer' / 'REVIEW-PACKET.md').exists(), reason='packet not built here')
def test_the_packet_on_disk_is_complete_blind_and_unreviewed():
    import csv
    packet = (RELEASE / 'reviewer' / 'REVIEW-PACKET.md').read_text(encoding='utf-8')
    with open(RELEASE / 'reviewer' / 'review-responses.csv', newline='', encoding='utf-8') as handle:
        sheet = list(csv.reader(handle))
    key = json.loads((RELEASE / 'coordinator' / 'coordinator-key.json').read_text(encoding='utf-8'))['items']
    assert brp.validate(packet, [r[0] for r in sheet[1:]], [k['item'] for k in key]) == []
    assert len(key) == 28 and 'READY FOR REVIEW' in packet
    sheet_text = '\n'.join(','.join(r) for r in sheet)
    assert brp.leaks(packet, key) == [] and brp.leaks(sheet_text, key) == []
    # Human results stay pending until a reviewer fills the sheet.
    assert not brp.responses_recorded(RELEASE / 'reviewer' / 'review-responses.csv')
