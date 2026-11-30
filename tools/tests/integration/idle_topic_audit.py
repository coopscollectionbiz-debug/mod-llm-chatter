"""Offline audit of what idle General talks about (fixture/simulation counts, no model, no client).

Samples the real selection code for N quiet idle openings:
- capital statements: CapitalTemplateChance decides template vs model line;
  templates are counted by their category, model lines by the topic pool;
- outside capitals: the GENERAL_CHAT_TOPICS draw for a plain statement.
RSS share comes from rss_replay.py (separate). Busy openings produce no line
(_general_busy holds them before any selection), so they are only counted.

    python tools/tests/integration/idle_topic_audit.py [--openings 2000] [--template-chance 100]
"""

import argparse
from collections import Counter
import json
from pathlib import Path
import random
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import chatter_ambient  # noqa: E402
from chatter_constants import GENERAL_CHAT_TOPICS, GENERAL_OFFTOPIC_TOPICS  # noqa: E402

TEMPLATE_GAME = {'lfg', 'trade', 'boost', 'portal', 'profession', 'guild'}


def audit(openings, template_chance, busy_share, seed, capital):
    # Offline only: profession templates read crafted-item data from the world
    # database; the audit must never open a database connection.
    chatter_ambient.query_profession_services = lambda *args, **kwargs: {}
    import mysql.connector

    def refuse(*args, **kwargs):
        raise mysql.connector.Error('idle_topic_audit is offline: no database connections')
    mysql.connector.connect = refuse
    random.seed(seed)
    rng = random.Random(seed)
    counts, recent, repeats = Counter(), [], 0
    bots = [{'name': f'Bot{i}', 'guid': 900000 + i, 'zone': 'Stormwind City', 'level': 30,
             'class': 'Warrior', 'race': 'Human'} for i in range(3)]
    for _ in range(openings):
        if rng.random() < busy_share:
            counts['held_busy'] += 1
            continue
        if capital and rng.randint(1, 100) <= template_chance:
            category, _ = chatter_ambient._build_city_template_exchange({}, bots[:1])
            key = f'template:{category}'
            counts['game_template' if category in TEMPLATE_GAME else 'social_template'] += 1
        else:
            topic = random.choice(GENERAL_CHAT_TOPICS)
            key = f'topic:{topic}'
            counts['offtopic_model_line' if topic in GENERAL_OFFTOPIC_TOPICS else 'game_model_line'] += 1
        if key in recent:
            repeats += 1
        recent = (recent + [key])[-10:]
    lines = openings - counts['held_busy']
    return {'capital': capital, 'template_chance': template_chance if capital else None, 'openings': openings,
            'held_busy': counts['held_busy'], 'lines': lines,
            'shares': {k: round(v / lines, 3) for k, v in counts.items() if k != 'held_busy'},
            'repeat_within_last_10': round(repeats / lines, 3)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--openings', type=int, default=2000)
    parser.add_argument('--template-chance', type=int, default=100)
    parser.add_argument('--busy-share', type=float, default=0.25)
    parser.add_argument('--seed', type=int, default=1128)
    args = parser.parse_args()
    for capital, chance in ((True, args.template_chance), (True, 60), (False, None)):
        print(json.dumps(audit(args.openings, chance or 0, args.busy_share, args.seed, capital)))


if __name__ == '__main__':
    main()
