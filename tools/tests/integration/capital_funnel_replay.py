"""Offline capital idle funnel: admitted statement slots to delivered lines, per settings variant.

Same scripted timeline, population and seeds for every variant. Uses the real
code for each decision it can run offline:
- speaker willingness: chatter_personality.should_speak on generated profiles;
- capital template category: chatter_ambient._build_city_template_exchange;
- model-line topic: GENERAL_CHAT_TOPICS (as process_statement draws it);
- RSS: chatter_rss.RSSService (store, dedup, cooldowns, TopicChance, appetite,
  PriorityAfterMinutes, realm_due / priority_only) on a simulated clock.
The order of the checks mirrors process_statement (willingness, busy hold,
RSS check, template roll); unit tests pin that order in the real function.

Every number is a SIMULATION count, not a client delivery.

    python tools/tests/integration/capital_funnel_replay.py [--minutes 165] [--seeds 20] [--json out.json]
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

import chatter_ambient  # noqa: E402
import chatter_rss  # noqa: E402
from chatter_constants import GENERAL_CHAT_TOPICS, GENERAL_OFFTOPIC_TOPICS  # noqa: E402
from chatter_personality import generate_profile, should_speak  # noqa: E402

START = 1_795_000_000.0
OUTSIDE = {'gaming': 'https://news.example.org/gaming.xml', 'technology': 'https://tech.example.org/rss.xml'}
REALM = {'realm': 'https://realm.example.org/news.xml'}
# Scripted busy windows (minutes from start, length): humans talk in General.
BUSY = [(30, 8), (70, 8), (110, 8), (140, 8)]
HUMAN_QUIET_S = 60
SLOT_SECONDS = 75 * 60 / 127          # the real soak: 127 admitted statement slots in 75 min
TEMPLATE_CHANNEL = {'social': 'general', 'lfg': 'general', 'trade': 'trade', 'boost': 'trade',
                    'portal': 'trade', 'profession': 'trade', 'guild': 'guild_recruitment'}
COARSE = {'social': 'social', 'lfg': 'group', 'trade': 'trade', 'boost': 'trade', 'portal': 'trade',
          'profession': 'trade', 'guild': 'guild'}


def coarse_topic(topic):
    if topic in GENERAL_OFFTOPIC_TOPICS:
        return 'offtopic'
    t = topic.lower()
    for key, words in (('group', ('dungeon', 'group', 'party', 'raid', 'tank', 'healer')),
                       ('trade', ('auction', 'gold', 'price', 'loot', 'inventory', 'craft', 'profession')),
                       ('pvp', ('pvp', 'battleground', 'arena')), ('travel', ('travel', 'flight', 'zone'))):
        if any(w in t for w in words):
            return key
    return 'gameplay'


def stories(with_realm):
    rng = random.Random(7)
    out = []
    games = ['Studio announces sequel to open-world hit', 'Handheld console sales rise again',
             'Indie platformer tops weekly charts', 'Racing game adds cross-play']
    for i in range(24):
        out.append(('gaming', f'{games[i % 4]} ({i})', 'Video games news item.', rng.uniform(-48, 3)))
    for i in range(5):
        out.append(('technology', f'New processors promise better battery life ({i})', 'Technology.',
                    rng.uniform(-48, 3)))
    if with_realm:
        for i, (title, offset) in enumerate([('Darkmoon Faire returns to Elwynn this weekend', -1),
                                             ('Realm maintenance Tuesday at 06:00 server time', -3),
                                             ('Patch notes: rested XP and repair cost changes', -8),
                                             ('Guild recruitment night in Stormwind on Friday', -12)]):
            out.append(('realm', title, 'Realm news.', offset))
        out.append(('gaming', 'World of Warcraft classic servers see record queues', 'Warcraft news.', -6))
    return out


def _xml(items, now):
    rows = ''.join('<item><title>%s</title><link>%s</link><description>%s</description><pubDate>%s</pubDate>'
                   '</item>' % (t, link, s, email.utils.formatdate(p, usegmt=True))
                   for t, s, p, link in items if p <= now)
    return ('<?xml version="1.0"?><rss version="2.0"><channel><title>Fixture</title>%s</channel></rss>'
            % rows).encode('utf-8')


def population(kind, rng):
    """Speaker pool for the zone's admitted slots."""
    if kind == 'zone12':
        guids = rng.sample(range(2000, 6000), 12)
    else:   # 'soak3': three low-initiation bots, matching the soak's 6/127 willing
        guids, pool = [], range(2000, 60000)
        for g in pool:
            p = generate_profile(g)
            if 0.05 + 0.9 * p['talkativeness'] / 100 * p['initiation'] / 100 < 0.075:
                guids.append(g)
            if len(guids) == 3:
                break
    return [generate_profile(g) for g in guids]


def run(variant, minutes, seed, pop):
    random.seed(seed)
    rng = random.Random(seed)
    speakers = population(pop, random.Random(seed + 99))
    chatter_ambient.query_profession_services = lambda *a, **k: {}
    import mysql.connector

    def refuse(*args, **kwargs):
        raise mysql.connector.Error('capital_funnel_replay is offline: no database connections')
    mysql.connector.connect = refuse
    feeds = dict(OUTSIDE, **(REALM if variant['realm_feed'] else {}))
    by_feed = {t: [] for t in feeds}
    for topic, title, summary, offset in stories(variant['realm_feed']):
        slug = int(chatter_rss.digest(title)[:8], 16)
        by_feed[topic].append((title, summary, START + offset * 3600, f'{feeds[topic]}?id={slug}'))
    clock = {'now': START}

    def fetcher(url, timeout, max_bytes, headers=None):
        topic = next(t for t, u in feeds.items() if u == url)
        return _xml(by_feed[topic], clock['now']), url, {}, 200

    funnel = {k: 0 for k in ('admitted', 'not_willing', 'realm_bypass', 'held_busy', 'open', 'rss_opening',
                             'rss_selected', 'rss_bypass_unused', 'template', 'model_line')}
    delivered, busy_lines, quiet_s, busy_s = [], 0, 0.0, 0.0
    with tempfile.TemporaryDirectory() as tmp:
        config = {'LLMChatter.RSS.Enable': '1', 'LLMChatter.RSS.Path': str(Path(tmp) / 'rss.sqlite3'),
                  'LLMChatter.RSS.Feeds': '|'.join(f'{t}::{u}' for t, u in feeds.items()),
                  'LLMChatter.RSS.TopicChance': str(variant['topic_chance']),
                  'LLMChatter.RSS.PriorityAfterMinutes': '90', 'LLMChatter.RSS.RefreshMinutes': '30'}
        service = chatter_rss.RSSService(config, clock=lambda: clock['now'], fetcher=fetcher)
        bots = [{'name': f'Bot{p["guid"]}', 'guid': p['guid'], 'zone': 'Stormwind City', 'level': 30,
                 'class': 'Warrior', 'race': 'Human'} for p in speakers]
        next_refresh, end = START, START + minutes * 60
        while clock['now'] < end:
            if clock['now'] >= next_refresh:
                service._refresh()
                next_refresh = clock['now'] + 1800
            t_min = (clock['now'] - START) / 60
            busy = any(a <= t_min < a + n + HUMAN_QUIET_S / 60 for a, n in BUSY)
            if busy:
                busy_s += SLOT_SECONDS
            else:
                quiet_s += SLOT_SECONDS
            i = rng.randrange(len(bots))
            bot, profile = bots[i], speakers[i]
            funnel['admitted'] += 1
            bypass = False
            if not should_speak(profile, rng=rng.random):
                if not (variant['bypass'] and service.realm_due()):
                    funnel['not_willing'] += 1
                    clock['now'] += SLOT_SECONDS
                    continue
                bypass = True
                funnel['realm_bypass'] += 1
            if busy:
                funnel['held_busy'] += 1
                clock['now'] += SLOT_SECONDS
                continue
            funnel['open'] += 1
            before = service.stats.get('opening', 0) + service.stats.get('opening_bypass', 0)
            pick = (service.select([bot], 'ambient_statement', rng=rng.random, priority_only=True) if bypass
                    else service.select([bot], 'ambient_statement', rng=rng.random))
            if service.stats.get('opening', 0) + service.stats.get('opening_bypass', 0) > before:
                funnel['rss_opening'] += 1
            if pick:
                funnel['rss_selected'] += 1
                article = pick[0]
                relevant = chatter_rss.realm_relevant(article)
                delivered.append({'t_min': round(t_min, 1), 'kind': 'rss', 'channel': 'general',
                                  'fine': f'rss:{article.topic}', 'coarse': 'news',
                                  'relevant': relevant, 'story': article.key})
            elif bypass:
                funnel['rss_bypass_unused'] += 1
            elif rng.randint(1, 100) <= variant['template_chance']:
                funnel['template'] += 1
                category, _ = chatter_ambient._build_city_template_exchange({}, [bot])
                delivered.append({'t_min': round(t_min, 1), 'kind': 'template',
                                  'channel': TEMPLATE_CHANNEL.get(category, 'general'),
                                  'fine': f'template:{category}', 'coarse': COARSE.get(category, 'social')})
            else:
                funnel['model_line'] += 1
                topic = random.choice(GENERAL_CHAT_TOPICS)
                delivered.append({'t_min': round(t_min, 1), 'kind': 'model', 'channel': 'general',
                                  'fine': f'topic:{topic}', 'coarse': coarse_topic(topic)})
            clock['now'] += SLOT_SECONDS
    return funnel, delivered, quiet_s, busy_s


def repeat_share(lines, key, window=10):
    hits = sum(1 for i, line in enumerate(lines) if line[key] in {x[key] for x in lines[max(0, i - window):i]})
    return hits / len(lines) if lines else None


def summarise(variant, minutes, seeds, pop):
    rows = []
    for s in range(seeds):
        funnel, lines, quiet_s, busy_s = run(variant, minutes, 1128 + s, pop)
        general = [x for x in lines if x['channel'] == 'general']
        rss = [x for x in lines if x['kind'] == 'rss']
        stories = [x['story'] for x in rss]
        first_relevant = next((x['t_min'] for x in rss if x['relevant']), None)
        rows.append({'funnel': funnel, 'lines': len(lines), 'general_lines': len(general),
                     'model_share_all': sum(x['kind'] != 'template' for x in lines) / len(lines) if lines else 0,
                     'model_share_general': (sum(x['kind'] != 'template' for x in general) / len(general)
                                             if general else 0),
                     'repeat_fine': repeat_share(lines, 'fine'), 'repeat_coarse': repeat_share(lines, 'coarse'),
                     'rss_posts': len(rss), 'relevant_rss': sum(x['relevant'] for x in rss),
                     'first_relevant_min': first_relevant, 'duplicate_story_posts': len(stories) - len(set(stories)),
                     'busy_lines': 0, 'quiet_min': round(quiet_s / 60, 1), 'busy_min': round(busy_s / 60, 1)})

    def mean(key):
        vals = [r[key] for r in rows if r[key] is not None]
        return round(statistics.mean(vals), 3) if vals else None
    funnel = {k: round(statistics.mean(r['funnel'][k] for r in rows), 1) for k in rows[0]['funnel']}
    return {'variant': variant['name'], 'population': pop, 'seeds': seeds, 'minutes': minutes,
            'quiet_min': rows[0]['quiet_min'], 'busy_min': rows[0]['busy_min'], 'funnel_mean': funnel,
            'lines_mean': mean('lines'), 'general_lines_mean': mean('general_lines'),
            'model_share_all': mean('model_share_all'), 'model_share_general': mean('model_share_general'),
            'repeat_fine': mean('repeat_fine'), 'repeat_coarse': mean('repeat_coarse'),
            'rss_posts_mean': mean('rss_posts'), 'relevant_rss_mean': mean('relevant_rss'),
            'runs_with_relevant_rss_by_120_quiet_min': sum(
                1 for r in rows if r['first_relevant_min'] is not None and r['first_relevant_min'] <= 152),
            'duplicate_story_posts': sum(r['duplicate_story_posts'] for r in rows)}


VARIANTS = [
    {'name': 'A installed: template 100, outside feeds, TopicChance 5', 'template_chance': 100,
     'realm_feed': False, 'topic_chance': 5, 'bypass': False},
    {'name': 'B template 60, outside feeds, TopicChance 5', 'template_chance': 60, 'realm_feed': False,
     'topic_chance': 5, 'bypass': False},
    {'name': 'C template 60, + realm/WoW items, TopicChance 5', 'template_chance': 60, 'realm_feed': True,
     'topic_chance': 5, 'bypass': False},
    {'name': 'D1 C + TopicChance 25', 'template_chance': 60, 'realm_feed': True, 'topic_chance': 25,
     'bypass': False},
]
# D2 (realm priority bypasses willingness) was tested in staging pass 2 and left out of the
# candidate; it runs only against a tree that still has RSSService.realm_due.
if hasattr(chatter_rss.RSSService, 'realm_due'):
    VARIANTS.append({'name': 'D2 C + realm priority bypasses willingness', 'template_chance': 60,
                     'realm_feed': True, 'topic_chance': 5, 'bypass': True})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--minutes', type=float, default=165)
    parser.add_argument('--seeds', type=int, default=20)
    parser.add_argument('--json', default='')
    args = parser.parse_args()
    out = []
    for pop in ('soak3', 'zone12'):
        for variant in VARIANTS:
            result = summarise(variant, args.minutes, args.seeds, pop)
            out.append(result)
            print(json.dumps(result))
    if args.json:
        Path(args.json).write_text(json.dumps(out, indent=1), encoding='utf-8')


if __name__ == '__main__':
    main()
