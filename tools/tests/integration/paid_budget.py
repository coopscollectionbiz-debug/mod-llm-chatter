"""Paid-request budget ledger for authorised evaluation passes.

Before a batch, ``reserve`` books its worst case (request cap x input and
output token caps, reasoning counted as output) against the pass budget and
refuses the batch if it cannot fit. After each request ``record`` books the
actual usage the provider reported; ``settle`` releases what a batch did not
use. The ledger is append-only JSONL outside the repo and holds only counts,
token totals and dollars: never prompts, replies or keys.

Prices are USD per 1M tokens, standard tier, short context, checked on the
OpenAI pricing page on 2026-11-28.
"""

import json
import os
from pathlib import Path
import threading
import time

PRICES = {
    'gpt-6-luna': (0.10, 0.50),
    'gpt-4o-mini': (0.15, 0.60),
}
DEFAULT_LEDGER = Path(os.environ.get('CHATTER_PAID_LEDGER', r'C:\WHE-Staging\Chatter2\logs\paid_budget.jsonl'))
DEFAULT_CAP = float(os.environ.get('CHATTER_PAID_CAP_USD', '10'))


class BudgetExceeded(RuntimeError):
    pass


def cost(model, prompt_tokens, completion_tokens):
    price_in, price_out = PRICES[model]
    return (prompt_tokens * price_in + completion_tokens * price_out) / 1_000_000


class Ledger:
    def __init__(self, path=DEFAULT_LEDGER, cap=DEFAULT_CAP):
        self.path = Path(path)
        self.cap = float(cap)
        self.lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _rows(self):
        if not self.path.exists():
            return []
        return [json.loads(line) for line in self.path.read_text(encoding='utf-8').splitlines() if line.strip()]

    def _append(self, row):
        row = {'ts': time.strftime('%Y-%m-%dT%H:%M:%S'), **row}
        with open(self.path, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps(row) + '\n')

    def state(self):
        spent, reserved, requests = 0.0, {}, 0
        for row in self._rows():
            if row['kind'] == 'record':
                spent += row['usd']
                requests += 1
                if row['batch'] in reserved:
                    reserved[row['batch']] = max(0.0, reserved[row['batch']] - row['usd'])
            elif row['kind'] == 'reserve':
                reserved[row['batch']] = row['usd']
            elif row['kind'] == 'settle':
                reserved.pop(row['batch'], None)
        held = sum(reserved.values())
        return {'cap': self.cap, 'spent': round(spent, 6), 'held': round(held, 6),
                'remaining': round(self.cap - spent - held, 6), 'requests': requests}

    def reserve(self, batch, model, max_requests, max_prompt_tokens, max_completion_tokens):
        worst = cost(model, max_requests * max_prompt_tokens, max_requests * max_completion_tokens)
        with self.lock:
            state = self.state()
            if worst > state['remaining']:
                raise BudgetExceeded(f'{batch}: worst case ${worst:.4f} exceeds remaining ${state["remaining"]:.4f}')
            self._append({'kind': 'reserve', 'batch': batch, 'model': model, 'max_requests': max_requests,
                          'max_prompt_tokens': max_prompt_tokens, 'max_completion_tokens': max_completion_tokens,
                          'usd': round(worst, 6)})
        return worst

    def record(self, batch, model, prompt_tokens, completion_tokens, reasoning_tokens=0, estimated=False):
        usd = cost(model, int(prompt_tokens or 0), int(completion_tokens or 0))
        with self.lock:
            self._append({'kind': 'record', 'batch': batch, 'model': model, 'prompt_tokens': int(prompt_tokens or 0),
                          'completion_tokens': int(completion_tokens or 0),
                          'reasoning_tokens': int(reasoning_tokens or 0), 'estimated': bool(estimated),
                          'usd': round(usd, 8)})
        return usd

    def settle(self, batch):
        with self.lock:
            self._append({'kind': 'settle', 'batch': batch})
        return self.state()


def estimate_tokens(text):
    """Conservative token estimate for a request with no usage block (about 3 chars per token)."""
    return max(1, len(text or '') // 3 + 8)


if __name__ == '__main__':
    print(json.dumps(Ledger().state(), indent=2))
