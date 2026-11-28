"""Blinded pairwise MODEL review (not human) for targeted_ab death arms. Paid; ledger-booked."""
import json, os, random, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2])); sys.path.insert(0, str(Path(__file__).resolve().parent))
import openai, paid_budget
from chatter_text import parse_single_response
from chatter_shared import cleanup_message
base, a, b = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
A = [json.loads(l) for l in open(base / f'death_{a}.jsonl', encoding='utf-8')]
B = [json.loads(l) for l in open(base / f'death_{b}.jsonl', encoding='utf-8')]
line = lambda r: cleanup_message(parse_single_response(r['raw'] or '')['message'])
client = openai.OpenAI(api_key=os.environ['OPENAI_API_KEY'], max_retries=0, timeout=60)
ledger = paid_budget.Ledger(); batch = f'pairwise-{a}-{b}'; ledger.reserve(batch, 'gpt-6-luna', len(A), 900, 600)
SYS = ('You compare two World of Warcraft party-chat lines a bot wrote right after a groupmate died. Which reads more like '
       'a real human player typing in that moment? Penalise questions nobody needs to answer, coaching, theatrics, '
       'invented facts (e.g. implying earlier deaths), stock phrasing. Return ONLY JSON {"better":"X"|"Y"|"tie",'
       '"x_natural":1-5,"y_natural":1-5}')
wins = {a: 0, b: 0, 'tie': 0}; nat = {a: [], b: []}
for ra, rb in zip(A, B):
    assert ra['case'] == rb['case'] and ra['sample'] == rb['sample']
    pair = [(a, line(ra)), (b, line(rb))]; random.Random(f"{ra['case']}|{ra['sample']}").shuffle(pair)
    who = 'a human player' if ra['human'] else 'another bot'
    body = f"{ra['dead']} ({who}) just died.\nX: {pair[0][1]}\nY: {pair[1][1]}"
    r = client.chat.completions.create(model='gpt-6-luna', reasoning_effort='low', max_completion_tokens=600,
                                       response_format={'type': 'json_object'},
                                       messages=[{'role': 'system', 'content': SYS}, {'role': 'user', 'content': body}])
    ledger.record(batch, 'gpt-6-luna', r.usage.prompt_tokens, r.usage.completion_tokens)
    v = json.loads(r.choices[0].message.content)
    winner = {'X': pair[0][0], 'Y': pair[1][0]}.get(v.get('better'), 'tie'); wins[winner] += 1
    nat[pair[0][0]].append(v.get('x_natural')); nat[pair[1][0]].append(v.get('y_natural'))
mean = lambda xs: round(sum(x for x in xs if isinstance(x, (int, float))) / max(1, len([x for x in xs if isinstance(x, (int, float))])), 2)
print(json.dumps({'wins': wins, 'natural_mean': {k: mean(v) for k, v in nat.items()}, 'budget': ledger.settle(batch)}))
