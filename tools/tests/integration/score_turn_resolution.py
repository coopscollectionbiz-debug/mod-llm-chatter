import json, sys
sys.path.insert(0, '.')
from chatter_social import shape_line, line_resolves
def score(path):
    d = json.load(open(path, encoding='utf-8')); tp = fp = tn = fn = 0; bad = []
    for c in d['cases']:
        got = line_resolves(shape_line(c['pending']), 7, shape_line(c['later']), 7 if c['same_speaker'] else 8)
        t = c['truth']
        tp += got and t; fp += got and not t; tn += (not got) and (not t); fn += (not got) and t
        if got != t: bad.append(c['id'])
    return f"correct {tp+tn}/{len(d['cases'])}; answers {tp}/{tp+fn}; asides kept {tn}/{tn+fp}; wrong {bad}"
for p in sys.argv[1:]: print(p.split('/')[-1], score(p))
