"""RSS relevance: focused feeds, junk titles, realm priority scope. Offline (no network).

Headlines marked (feed) are from the 2026-11-30 public feed snapshot used by the
RSS selection audit; the others are written as borderline cases.
"""

from dataclasses import replace
import json
from pathlib import Path
import sys

import pytest

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent))
sys.path.insert(0, str(TESTS))

import chatter_rss as rss  # noqa: E402
from test_rss_topics import NOW, Clock, feed, offline  # noqa: E402,F401

GAMES = 'https://games.example.org/news.xml'
BROAD = 'https://broad.example.org/top.xml'
REALM = 'https://realm.example.org/news.xml'
BOT = {'guid': 1, 'name': 'Quiet'}


def art(title, topic='gaming', source='', summary=''):
    base = rss.parse_feed('gaming', GAMES, feed())[0]
    return replace(base, title=title, topic=topic, source=source, summary=summary)


# -- focused feeds: the category is the topic signal ---------------------------

@pytest.mark.parametrize('title', [
    'The Witcher 4 First Plot Details Officially Confirmed - ScreenRant',                     # (feed)
    'GTA 6 has surpassed 53 million units sold in one week, already close to becoming an '
    'all-time Top 10 best-selling game - TweakTown',                                           # (feed)
    'RuneScape Players Told to Reset Passwords After Security Breach - PCMag',                 # (feed)
    'How to watch The Game Awards 2026',
    'Nintendo reveals filming locations for the Zelda movie',
    'GTA 6 is the fastest-selling game of all time',
    'Ranked play returns to Overwatch next season',
])
def test_named_game_stories_count_in_a_focused_feed_but_not_a_keyword_feed(title):
    source = title.rsplit(' - ', 1)[1] if ' - ' in title else ''
    item = art(title, source=source)
    assert rss.junk_title(item) is None
    assert rss.relevant(item, focused=True)


def test_keyword_feeds_keep_the_old_rule():
    witcher = art('The Witcher 4 First Plot Details Officially Confirmed - ScreenRant', source='ScreenRant')
    assert not rss.relevant(witcher)               # unmarked feed: still needs a topic word
    assert rss.relevant(art('Video game voice actors reach agreement'))
    assert rss.relevant(art('Adobe: Video Games, Consumer Electronics Drive Black Friday Online Sales to '
                            '$13.1 Billion - Media Play News', source='Media Play News'))   # (feed)


@pytest.mark.parametrize('title', [
    'Hunter Schafer reveals what she did for the first time after surgery - Page Six',    # (feed, celebrity)
    'NFL Week 12 winners and losers: Sam Darnold costs Seahawks in rivalry loss',           # (feed, sport)
    'Upcoming iPhone seems to make big change to camera - Cleveland.com',                   # (feed, gadget)
])
def test_broad_page_labelled_gaming_does_not_make_unrelated_items_gaming_news(title):
    assert not rss.relevant(art(title))


# -- junk titles -------------------------------------------------------------------

@pytest.mark.parametrize('title,reason', [
    ('Cyber Monday GTA 6 deals - all the best prices on the game, bundles, and peripherals', 'deal'),   # (feed)
    ('Save $50 on the Best Nintendo Switch 2 Bundle - WIRED', 'deal'),                                   # (feed)
    ('PlayStation 5 consoles are on sale for Cyber Monday', 'deal'),                                      # (feed)
    ('With these 72% off deals, I can finally afford my ideal PS5 collection', 'deal'),                  # (feed)
    ('GTA 6: All Peewees Billboard locations, rewards', 'guide'),                                         # (feed)
    ('GTA 6 Another Life walkthrough', 'guide'),                                                         # (feed)
    ("Perplexity's Rogue PvP Guide - WoW Forever - Mobalytics", 'guide'),                                # (feed)
    ('How to Open the Evergreen Cabin and Get the Tallaloko Knife in GTA 6', 'guide'),                   # (feed)
    ("10 Best '90s Arcade Games, Ranked Once and for All - Comic Book Resources", 'listicle'),            # (feed)
    ('Rockstar Has 5 of the Top 25 Best Games of All Time - IMDb', 'listicle'),                          # (feed)
    ('7 Retro Video Games That Still Hold Up Better Than Modern Releases - Vocal', 'listicle'),          # (feed)
])
def test_deal_guide_and_listicle_titles_are_refused_even_in_focused_feeds(title, reason):
    source = title.rsplit(' - ', 1)[1] if ' - ' in title else ''
    item = art(title, source=source)
    assert rss.junk_title(item) == reason
    assert not rss.relevant(item, focused=True)
    assert not rss.relevant(item)


@pytest.mark.parametrize('title,topic', [
    ('How a fan deal brought the cancelled Marvel series back to life', 'geek'),
    ('Wizards closes deal to put Magic: The Gathering cards in every LEGO store', 'geek'),
    ('Microsoft closes deal to buy the studio behind a hit RPG', 'gaming'),
])
def test_news_using_deal_or_how_survives_the_junk_check(title, topic):
    item = art(title, topic=topic)
    assert rss.junk_title(item) is None
    assert rss.relevant(item, focused=True)


def test_realm_news_is_exempt_from_title_checks_but_not_from_promotions():
    assert rss.relevant(art('Darkmoon Faire guide: where to find the tents this weekend', topic='realm'))
    assert not rss.relevant(art('Buy WoW gold 50% off this weekend', topic='realm'))


# -- realm priority is this server's news only ---------------------------------------

@pytest.mark.parametrize('title', [
    'Mark Darrah: EA acquired BioWare for the sake of a "World of Warcraft killer," with the Mass Effect '
    'and Dragon Age teams',                                                                              # (feed)
    'World of Warcraft: Forever Players Need to Circle December 9 on Their Calendars',                   # (feed)
])
def test_outside_warcraft_stories_are_gaming_news_not_realm_news(title):
    item = art(title)
    assert rss.relevant(item)                      # still eligible as gaming news ("Warcraft" keyword)
    assert not rss.realm_relevant(item)
    assert rss.realm_relevant(art('Realm maintenance Tuesday 06:00 server time', topic='realm'))


def service(tmp_path, feeds, docs, **options):
    config = {'LLMChatter.RSS.Enable': '1', 'LLMChatter.RSS.Path': str(tmp_path / 'rss.sqlite3'),
              'LLMChatter.RSS.Feeds': feeds, 'LLMChatter.RSS.TopicChance': '5'}
    config.update({'LLMChatter.RSS.' + k: str(v) for k, v in options.items()})

    def fetcher(url, timeout, max_bytes, headers=None):
        # One channel holding every item of the single-item fixture documents.
        items = [doc.split(b'<item>', 1)[1].split(b'</item>', 1)[0] for doc in docs[url]]
        body = (b'<rss version="2.0"><channel><title>Example Feed</title>'
                + b''.join(b'<item>' + i + b'</item>' for i in items) + b'</channel></rss>')
        return body, url, {}, 200
    clock = Clock()
    return rss.RSSService(config, clock=clock, fetcher=fetcher), clock


def test_outside_warcraft_story_never_skips_the_roll(tmp_path):
    docs = {GAMES: [feed(title='Mark Darrah: EA wanted a World of Warcraft killer', link='https://g/1'),
                    feed(title='World of Warcraft: Forever raids open December 9', link='https://g/2')]}
    instance, clock = service(tmp_path, f'gaming::{GAMES}', docs)
    instance.refresh()
    assert len(instance.articles) == 2
    for _ in range(12):
        assert instance.select([BOT], 'ambient_statement', rng=lambda: 0.99) is None
        clock.advance(30 * 60)
    assert instance.stats['priority'] == 0


def test_realm_story_still_takes_priority_beside_outside_warcraft_news(tmp_path):
    docs = {REALM: [feed(title='Darkmoon Faire returns to Elwynn this weekend', link='https://r/1')],
            GAMES: [feed(title='World of Warcraft: Forever raids open December 9', link='https://g/2')]}
    instance, clock = service(tmp_path, f'realm::{REALM}|gaming::{GAMES}', docs)
    instance.refresh()
    assert instance.select([BOT], 'ambient_statement', rng=lambda: 0.99) is None
    clock.advance(91 * 60)
    picked = instance.select([BOT], 'ambient_statement', rng=lambda: 0.99)
    assert picked and picked[0].topic == 'realm' and instance.stats['priority'] == 1


# -- configuration ---------------------------------------------------------------------

def test_focused_marker_is_parsed_and_unknown_markers_are_ignored(tmp_path):
    feeds = (f'gaming:focused::{GAMES}|geek::{BROAD}|gaming:everything::https://x.example.org/f.xml'
             f'|technology::https://t.example.org/t.xml')
    instance, _ = service(tmp_path, feeds, {})
    # technology is a retired category (owner decision, 2026-11-30): refused like a typo.
    assert instance.feeds == [('gaming', GAMES), ('geek', BROAD)]
    assert instance.focused == {GAMES}


def test_focused_feed_stores_named_game_story_and_unmarking_removes_it(tmp_path):
    docs = {GAMES: [feed(title='The Witcher 4 First Plot Details Officially Confirmed', link='https://g/w4'),
                    feed(title='Save $50 on the Best Nintendo Switch 2 Bundle', link='https://g/deal')]}
    focused, clock = service(tmp_path, f'gaming:focused::{GAMES}', docs)
    focused.refresh()
    assert [a.title for a in focused.articles] == ['The Witcher 4 First Plot Details Officially Confirmed']
    plain, _ = service(tmp_path, f'gaming::{GAMES}', docs)   # same store, marker removed
    plain.refresh()
    assert plain.articles == ()


# -- relevance is not factual confidence -------------------------------------------------

@pytest.mark.parametrize('title,source', [
    ('Billboard: GTA VI: The Album debuts at No. 1 on the Billboard 200', 'Billboard'),
    ('Rumor: Ocarina of Time remake reportedly in development, insider claims', 'Example Wire'),
    ('GTA 6 has surpassed 53 million units sold in one week', 'TweakTown'),
])
def test_prompt_carries_the_headline_and_date_but_no_outlet_and_treats_claims_as_unverified(title, source):
    block = rss.context_block(art(title, source=source), ['Quiet'], 1100)
    data = json.loads(block.split('<rss_data>')[1].split('</rss_data>')[0])
    # Owner review: "...via TweakTown" sounds manufactured, so no outlet, feed or host reaches the model.
    assert 'source_as_reported_by_feed' not in data and 'feed_title' not in data and 'feed_host' not in data
    assert 'example.org' not in block and 'TweakTown' not in block
    if title.startswith(source + ':'):
        assert data['title'] == title[len(source) + 1:].strip()   # "Billboard: ..." loses the credit
    else:
        assert data['title'] == title
    assert data['published_utc'] and 'link' not in data
    assert 'claims are unverified' in rss.RULES and 'Invent no details or sources' in rss.RULES


# -- owner decision (2026-11-30): video games and nerd culture only ---------------------

@pytest.mark.parametrize('title', [
    'The First Star Wars: Starfighter Teaser Is Finally Here',                      # io9, 2026-11-30
    'The Lord of the Rings: The Hunt for Gollum Casts Sam Heughan',                 # io9
    'Is Avengers: Doomsday Afraid of Itself?',                                      # io9
    'Alternate cover for Dungeons & Dragons Player\'s Handbook radiates a wholesome vibe',  # Dicebreaker
    'This new eBay rival for TCGs wants to make buying ungraded Pokemon cards easier',      # Dicebreaker
])
def test_nerd_culture_titles_match_the_geek_keywords_on_an_unmarked_feed(title):
    assert rss.relevant(art(title, topic='geek'))


@pytest.mark.parametrize('title', [
    'Three questions facing Nvidia\'s Jensen Huang as he appears before Congress',   # BBC Technology
    'Pensions and benefits services still down',
])
def test_general_tech_news_is_not_nerd_culture(title):
    assert not rss.relevant(art(title, topic='geek'))


def test_retired_topics_are_refused_everywhere():
    assert rss.TOPICS == {'gaming', 'geek', 'realm'}
    for retired in ('technology', 'sports', 'science', 'entertainment', 'general'):
        with pytest.raises(ValueError):
            rss.parse_feed(retired, GAMES, feed())
        # An entry cached under a retired category before the change is never selected.
        assert not rss.relevant(replace(art('New Marvel trailer'), topic=retired), focused=True)


def test_stored_profiles_map_retired_interests_without_touching_the_rest(tmp_path):
    import sqlite3
    from chatter_personality import NEWS, ProfileStore, current_news, generate_profile
    assert set(NEWS) == {'none', 'gaming', 'geek'} and len(NEWS) == 6
    assert current_news(['technology']) == ['gaming'] and current_news(['entertainment']) == ['geek']
    assert current_news(['sports']) == ['none'] and current_news(['none', 'geek']) == ['geek']
    assert current_news([]) == ['none']
    store = ProfileStore(tmp_path / 'p.sqlite3')
    profile = store.get(7)
    stored = dict(profile, news_interests=['technology'])
    db = sqlite3.connect(tmp_path / 'p.sqlite3')
    with db:
        db.execute('UPDATE profiles SET profile = ? WHERE guid = 7', (json.dumps(stored),))
    db.close()
    again = ProfileStore(tmp_path / 'p.sqlite3').get(7)
    assert again['news_interests'] == ['gaming']
    assert {k: v for k, v in again.items() if k != 'news_interests'} == \
        {k: v for k, v in profile.items() if k != 'news_interests'}
    # Same RNG pool size and order: every generated field but the interest label is unchanged.
    assert generate_profile(1)['news_interests'] == ['gaming']


@pytest.mark.parametrize('title,expected', [
    ('Best MTG Commander precons 2026', 'guide'),                                   # Wargamer, 2026-11-30
    ('The best Pokemon TCG decks for the new format', 'guide'),
    ('Two MTG players disqualified for alleged cheating at Eternal Weekend Asia', None),   # Wargamer
    ('Pricey Pokemon card with only 15 copies sells for an eye-watering $2.57 million', None),
    ('Best Picture race heats up as Dune: Part Three opens', None),
])
def test_evergreen_tabletop_buying_guides_are_refused(title, expected):
    assert rss.junk_title(art(title, topic='geek')) == expected
