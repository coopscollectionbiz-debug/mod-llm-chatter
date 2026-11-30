"""Offline RSS replay: the same feed timeline and quiet/busy openings against selection variants.

Runs the real chatter_rss.RSSService (store, dedup, cooldowns, chance,
appetite, priority) on a simulated clock with a fixture fetcher. No network,
no model calls. Speakers are generated profiles (chatter_personality, no
store), so news interests follow the shipped distribution.

Every number printed is a fixture/simulation count, not a client delivery.

    python tools/tests/integration/rss_replay.py [--hours 12] [--opening-seconds 120]
        [--busy-share 0.25] [--seed 1128] [--json out.json]
"""

import argparse
import email.utils
import json
from pathlib import Path
import random
import statistics
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))

import chatter_rss  # noqa: E402

START = 1_795_000_000.0   # fixed simulated epoch
FEEDS = {
    'gaming': 'https://news.example.org/gaming.xml',
    'technology': 'https://tech.example.org/rss.xml',
    'realm': 'https://realm.example.org/news.xml',
}


def _stories():
    """The same story timeline for every variant: (topic, title, summary, published_offset_h)."""
    rng = random.Random(7)
    out = []
    # Outside gaming news like the live Google News search (about 40 relevant per 72 h, none about WoW).
    games = ['Studio announces sequel to open-world hit', 'Handheld console sales rise again',
             'Indie platformer tops weekly charts', 'Racing game adds cross-play',
             'Esports league expands to new cities', 'Retro collection gets release date',
             'Shooter patch rebalances weapons', 'Survival game leaves early access']
    for i in range(52):
        out.append(('gaming', f'{games[i % len(games)]} ({i})', 'Video games news item.', rng.uniform(-60, 12)))
    for i in range(5):
        out.append(('technology', f'New processors promise better battery life ({i})', 'Technology news.',
                    rng.uniform(-60, 12)))
    # Realm-relevant: announcements, maintenance, events, patch notes, WoW stories.
    realm = [('Realm maintenance Tuesday 06:00 server time', 'Scheduled maintenance, about two hours.'),
             ('Darkmoon Faire returns to Elwynn this weekend', 'Realm event.'),
             ('Patch notes: rested XP and repair cost changes', 'Realm patch notes.'),
             ('Guild recruitment night in Stormwind on Friday', 'Realm community event.'),
             ('Hotfix: Deadmines loot table corrected', 'Realm hotfix.'),
             ('Brewfest preparations begin in Ironforge', 'Realm event.')]
    for i, (title, summary) in enumerate(realm):
        out.append(('realm', title, summary, -6 + i * 3.0))
    wow = ['World of Warcraft classic servers see record queues', 'Blizzard shares Warcraft anniversary plans']
    for i, title in enumerate(wow):
        out.append(('gaming', title, 'Warcraft news.', -3 + i * 5.0))
    return out


def _xml(items, now):
    rows = []
    for title, summary, published, link in items:
        if published > now:
            continue
        rows.append('<item><title>%s</title><link>%s</link><description>%s</description><pubDate>%s</pubDate></item>' % (
            title, link, summary, email.utils.formatdate(published, usegmt=True)))
    return ('<?xml version="1.0"?><rss version="2.0"><channel><title>Fixture</title>%s</channel></rss>'
            % ''.join(rows)).encode('utf-8')


def run(variant, hours, opening_seconds, busy_share, seed, capital=True):
    random.seed(seed)
    rng = random.Random(seed)
    stories = _stories()
    topics = variant['topics']
    by_feed = {t: [] for t in topics}
    for topic, title, summary, offset in stories:
        if topic in topics:
            slug = int(chatter_rss.digest(title)[:8], 16)
            by_feed[topic].append((title, summary, START + offset * 3600, f'{FEEDS[topic]}?id={slug}'))
    clock = {'now': START}

    def fetcher(url, timeout, max_bytes, headers=None):
        topic = next(t for t, u in FEEDS.items() if u == url)
        return _xml(by_feed[topic], clock['now']), url, {}, 200

    with tempfile.TemporaryDirectory() as tmp:
        config = {'LLMChatter.RSS.Enable': '1', 'LLMChatter.RSS.Path': str(Path(tmp) / 'rss.sqlite3'),
                  'LLMChatter.RSS.Feeds': '|'.join(f'{t}::{FEEDS[t]}' for t in topics),
                  'LLMChatter.RSS.TopicChance': str(variant['chance']),
                  'LLMChatter.RSS.PriorityAfterMinutes': str(variant['priority']),
                  'LLMChatter.RSS.RefreshMinutes': '60'}
        service = chatter_rss.RSSService(config, clock=lambda: clock['now'], fetcher=fetcher)
        guids = list(range(910000, 910040))
        held = eligible = 0
        posts = []
        next_refresh = START
        end = START + hours * 3600
        busy_until = START
        while clock['now'] < end:
            if clock['now'] >= next_refresh:
                service._refresh()
                next_refresh = clock['now'] + 3600
            # Busy stretches: humans talking; ambient openings are held (no RSS check).
            if clock['now'] >= busy_until and rng.random() < busy_share / 4:
                busy_until = clock['now'] + rng.uniform(120, 600)
            if clock['now'] < busy_until:
                held += 1
            else:
                eligible += 1
                guid = rng.choice(guids)
                selection = service.select([{'name': f'Bot{guid}', 'guid': guid}], 'ambient_statement', rng=rng.random)
                if selection:
                    article, _ = selection
                    posts.append({'t_h': round((clock['now'] - START) / 3600, 2), 'topic': article.topic,
                                  'age_h': round((clock['now'] - article.published) / 3600, 1),
                                  'realm_relevant': article.topic == 'realm' or 'arcraft' in article.title
                                  or 'Blizzard' in article.title})
            clock['now'] += opening_seconds
        stored = service.articles
    fresh_relevant = len(stored)
    relevant_ids = [p for p in posts if p['realm_relevant']]
    per_hour = len(posts) / hours
    return {
        'variant': variant['name'], 'chance': variant['chance'], 'priority_after_min': variant['priority'],
        'feeds': topics, 'capital_rss_check': capital,
        'openings': {'total': held + eligible, 'held_busy': held, 'eligible_quiet': eligible},
        'stories_in_store_at_end': fresh_relevant,
        'stages': dict(service.stats),
        'posts': len(posts), 'posts_per_hour': round(per_hour, 2),
        'realm_or_wow_posts': len(relevant_ids),
        'max_gap_h': round(max((b['t_h'] - a['t_h'] for a, b in zip(posts, posts[1:])), default=hours), 2),
        'median_age_at_post_h': statistics.median([p['age_h'] for p in posts]) if posts else None,
        'post_times_h': [p['t_h'] for p in posts],
    }


VARIANTS = [
    {'name': 'current: gaming+technology, TopicChance 5', 'topics': ['gaming', 'technology'], 'chance': 5,
     'priority': 0},
    {'name': 'realm mix, TopicChance 5', 'topics': ['gaming', 'technology', 'realm'], 'chance': 5, 'priority': 0},
    {'name': 'current mix, TopicChance 5, priority after 90 min', 'topics': ['gaming', 'technology'], 'chance': 5,
     'priority': 90},
    {'name': 'realm mix, TopicChance 5, priority after 90 min', 'topics': ['gaming', 'technology', 'realm'],
     'chance': 5, 'priority': 90},
    {'name': 'realm mix, TopicChance 15 (blanket volume increase, for comparison)',
     'topics': ['gaming', 'technology', 'realm'], 'chance': 15, 'priority': 0},
]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--hours', type=float, default=12)
    parser.add_argument('--opening-seconds', type=float, default=120)
    parser.add_argument('--busy-share', type=float, default=0.25)
    parser.add_argument('--seeds', type=int, default=5)
    parser.add_argument('--json', default='')
    args = parser.parse_args()
    results = []
    for variant in VARIANTS:
        runs = [run(variant, args.hours, args.opening_seconds, args.busy_share, 1128 + s) for s in range(args.seeds)]
        merged = {'variant': variant['name'], 'seeds': args.seeds, 'hours_each': args.hours,
                  'opening_seconds': args.opening_seconds,
                  'eligible_openings_per_run': statistics.mean(r['openings']['eligible_quiet'] for r in runs),
                  'held_openings_per_run': statistics.mean(r['openings']['held_busy'] for r in runs),
                  'posts_per_run': [r['posts'] for r in runs],
                  'realm_or_wow_posts_per_run': [r['realm_or_wow_posts'] for r in runs],
                  'posts_per_hour_mean': round(statistics.mean(r['posts_per_hour'] for r in runs), 3),
                  'max_gap_h_per_run': [r['max_gap_h'] for r in runs],
                  'stages_run1': runs[0]['stages']}
        results.append(merged)
        print(json.dumps(merged))
    if args.json:
        Path(args.json).write_text(json.dumps(results, indent=1), encoding='utf-8')


if __name__ == '__main__':
    main()
