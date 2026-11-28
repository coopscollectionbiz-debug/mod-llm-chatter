"""Metrics for targeted_ab.py outputs, all arms parsed with the current parser."""
import json, re, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from chatter_text import parse_single_response
from chatter_shared import cleanup_message, parse_conversation_response
AGREE = re.compile(r"^\W*(yeah|yep|yes|agreed|true|right|exactly|same|totally|for sure|good call|fair)\b", re.I)
COACH = re.compile(r"\b(regroup|be (more )?careful|stay sharp|focus up|pull better|stick together|next time)\b", re.I)
WORD = re.compile(r"[a-z']+")


def death(path):
    rows = [json.loads(l) for l in open(path, encoding='utf-8')]
    lines = [cleanup_message(parse_single_response(r['raw'] or '')['message']) for r in rows]
    n = len(lines)
    first = [(WORD.findall(t.casefold()) or [''])[0] for t in lines]
    top = max(set(first), key=first.count)
    return {'n': n, 'question': round(sum('?' in t for t in lines) / n, 2),
            'opens_with_name': round(sum(bool(re.match(r'\W*' + re.escape(r['dead']), t, re.I)) for r, t in zip(rows, lines)) / n, 2),
            'coaching': round(sum(bool(COACH.search(t)) for t in lines) / n, 2),
            'top_first_word': f'{top} {first.count(top)/n:.2f}', 'distinct': round(len(set(lines)) / n, 2),
            'avg_chars': round(sum(map(len, lines)) / n), 'examples': lines[:6]}


def idle(path):
    later = agree = 0
    for line in open(path, encoding='utf-8'):
        r = json.loads(line)
        for m in (parse_conversation_response(r['raw'] or '', r['bots']) or [])[1:]:
            text = m.get('message') if isinstance(m, dict) else str(m)
            later += 1
            agree += bool(AGREE.search(text or ''))
    return {'later_lines': later, 'agreement_openers': agree, 'rate': round(agree / max(1, later), 2)}


if __name__ == '__main__':
    base = Path(sys.argv[1])
    for arm in sys.argv[2:]:
        kind, _, name = arm.partition(':')
        print(kind, name, json.dumps((death if kind == 'death' else idle)(base / f'{kind}_{name}.jsonl'), ensure_ascii=False))
