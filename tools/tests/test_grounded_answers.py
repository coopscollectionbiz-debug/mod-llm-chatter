"""Grounded-answers pass: fail-closed validation, scoped refusals, follow-ups,
dungeon and zone levels, boss loot lists, command hints (offline, no model calls)."""

import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent))
sys.path.insert(0, str(TESTS / 'integration'))

import chatter_factual as factual  # noqa: E402
import chatter_followup as followup  # noqa: E402
import chatter_surfaces  # noqa: E402
from chatter_evidence import Evidence  # noqa: E402

CONFIG = {'LLMChatter.Provider': 'openai', 'LLMChatter.Model': 'gpt-6-luna', 'LLMChatter.OpenAI.ApiKey': 'x',
          'LLMChatter.Knowledge.Enable': '0', 'LLMChatter.LLM.MaxRetries': '0'}
SPEAKER = {'guid': 910006, 'name': 'Vessa', 'class': 'Mage', 'race': 'Gnome', 'level': 30, 'gender': 'female'}


def _client(text):
    client = MagicMock()
    reply = SimpleNamespace(content=json.dumps({'message': text}), tool_calls=None, refusal=None)
    client.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=reply, finish_reason='stop')], usage=None)
    return client


@pytest.fixture
def surfaces():
    import chatter_lifecycle
    import chatter_unslop
    saved = (chatter_surfaces._enabled, dict(chatter_surfaces._stats), chatter_lifecycle._registry,
             chatter_unslop._enabled, chatter_unslop._reject_soft)
    chatter_surfaces.configure(CONFIG)
    followup.reset()
    yield
    followup.reset()
    (chatter_surfaces._enabled, stats, chatter_lifecycle._registry, chatter_unslop._enabled,
     chatter_unslop._reject_soft) = saved
    chatter_surfaces._stats.clear()
    chatter_surfaces._stats.update(stats)


def _party(message, reply, asker='Tamsin', group=1, extra=None):
    from chatter_reply import generate_reactive_reply
    event = {'event_type': 'bot_group_player_msg',
             'extra_data': dict({'player_message': message, 'group_id': group, 'player_name': asker}, **(extra or {}))}
    metadata = {}
    with chatter_surfaces.dispatch_context(None, event):
        result = generate_reactive_reply(
            client=_client(reply), config=CONFIG, speaker=SPEAKER, channel='party', asker=asker, message=message,
            transcript=(), audience_note='synthetic', live=None, intents=[], deadline=None, label='group_player_msg',
            allow_fallback=True, metadata=metadata)
    return result, metadata


# -- fail closed ---------------------------------------------------------------------

def test_validation_failure_fails_closed_on_an_in_scope_question(surfaces, monkeypatch):
    def broken(text, player, recs):
        raise RuntimeError('injected')
    monkeypatch.setattr(factual, 'CHECKERS', [broken] + list(factual.CHECKERS))
    before = factual.FAILURES.get('RuntimeError', 0)
    result, metadata = _party('how do i get to redridge from here?', 'take the tram and fly')
    assert metadata.get('rejected') == 'validation_error'
    assert result.fallback and result.message and 'fly' not in result.message
    assert factual.FAILURES['RuntimeError'] == before + 1          # counted, no text kept
    assert all(isinstance(k, str) and isinstance(v, int) for k, v in factual.FAILURES.items())


def test_validation_failure_leaves_small_talk_alone(surfaces, monkeypatch):
    def broken(text, player, recs):
        raise RuntimeError('injected')
    monkeypatch.setattr(factual, 'CHECKERS', [broken] + list(factual.CHECKERS))
    result, metadata = _party('lol nice', 'haha yeah')
    assert result.message == 'haha yeah' and not metadata.get('rejected')


def test_general_discards_on_validation_failure(monkeypatch):
    def broken(text, player, recs):
        raise ValueError('injected')
    monkeypatch.setattr(factual, 'CHECKERS', [broken])
    assert factual.check('yeah it drops there', '', 'what drops wool?') == 'validation_error'
    assert factual.check('sure', '', 'gg all') == ''


def test_successful_validation_is_unchanged(surfaces):
    result, metadata = _party('anyone else lagging?', 'bit laggy here too')
    assert result.message == 'bit laggy here too' and not metadata.get('rejected')


# -- scoped refusals -------------------------------------------------------------------

@pytest.mark.parametrize('player, reply, reason', [
    ('whats linen going for', '10s a stack', 'unsupported_price'),
    ('is the faire in town?', 'yeah in goldshire till sunday', 'unsupported_event'),
    ('we saved to dm?', 'nah fresh', 'unsupported_state'),
    ('how many boars left for me?', '4 more', 'unsupported_state'),
    ('am i high enough for this?', "yeah you're fine", 'unsupported_eligibility'),
    ('do i have aggro?', "yeah it's on you", 'unsupported_state'),
    ('how much gold you got', 'like 40g', 'unsupported_state'),
    ('anyone got wool to spare?', "maybe 20 or so, i'll mail it", 'unsupported_ability'),   # hedge does not excuse
    ('need a tank for wc', "i'll tank, sending invite", 'unsupported_ability'),              # unsolicited offer
    ('can someone rez me pls', 'rezzing you now if i can', 'unsupported_ability'),
    ('do you remember what i like?', 'you like healing', 'unsupported_memory'),
])
def test_scoped_claims_are_refused(player, reply, reason):
    assert factual.check(reply, '', player) == reason


@pytest.mark.parametrize('player, reply', [
    ('whats linen going for', 'cheap usually'),
    ('is the faire in town?', 'no idea, check the calendar'),
    ('we saved to dm?', 'not sure'),
    ('do i have aggro?', 'think the tank has it'),
    ('need a tank for wc', 'what level?'),
    ('anyone got wool to spare?', "not sure, haven't checked"),
    ('gg all', 'gg, fun run'),
    ('where is gryan stoutmantle?', 'westfall somewhere i think'),
])
def test_hedges_and_social_pass(player, reply):
    assert factual.check(reply, '', player) == ''


def test_memory_claim_passes_when_a_memory_note_reached_the_prompt():
    prompt = '{"kind":"relationship","source":"memory","status":"verified","note":"prefers healing"}'
    assert factual.check('you like healing', prompt, 'do you remember what i like?') == ''


# -- command hints ---------------------------------------------------------------------

def test_summon_hint_only_with_master_authority():
    hint = factual.uncertainty_line(1, 'can you summon me?', reason='unsupported_ability', command_authority=2)
    assert 'type summon' in hint and 'come to you' in hint
    other = factual.uncertainty_line(1, 'can you summon me?', reason='unsupported_ability', command_authority=0)
    assert 'summon' not in other
    assert 'summon' not in factual.uncertainty_line(1, 'can you summon me?', reason='unsupported_ability')


def test_summon_request_through_the_handler_uses_the_event_authority(surfaces):
    master, _ = _party('can you summon me?', 'sure, summoning now', extra={'command_authority': 2})
    stranger, _ = _party('can you summon me?', 'sure, summoning now', extra={'command_authority': 0})
    assert 'type summon' in master.message
    assert 'summon' not in stranger.message and stranger.fallback


# -- follow-ups ------------------------------------------------------------------------

QUEST = Evidence('quest', 'server_data', 'found', {'title': 'The Defias Brotherhood', 'started_by': [
    {'type': 'npc', 'name': 'Gryan Stoutmantle', 'spawn_map': 0, 'spawn_zone': 'Westfall'}]})
ROUTE = Evidence('route', 'server_data', 'partial', {'to': 'Duskwood', 'town': 'Darkshire', 'from': 'unknown',
                                                     'borders': ['Elwynn Forest (north)']})


def _in_scope(group=1, kind='bot_group_player_msg'):
    return chatter_surfaces.dispatch_context(None, {'event_type': kind, 'extra_data': {'group_id': group,
                                                                                       'player_guid': 5, 'bot_guid': 9}})


def test_followup_location_same_asker_once(surfaces):
    with _in_scope():
        followup.remember('party', 'Tamsin', [QUEST])
        carried = followup.resolve('party', 'Tamsin', 'where is he?')
        again = followup.resolve('party', 'Tamsin', 'where is he?')
    assert carried[0].facts['npc'] == 'Gryan Stoutmantle' and carried[0].facts['spawn_zone'] == 'Westfall'
    assert carried[0].facts['followup'] == 'location' and again == []


def test_followup_route_completes_the_original_query(surfaces):
    with _in_scope():
        followup.remember('party', 'Tamsin', [ROUTE])
        carried = followup.resolve('party', 'Tamsin', 'stormwind')
    assert carried[0].facts['from'] == 'Stormwind City' and carried[0].facts['followup'] == 'route'
    assert carried[0].facts['to'] == 'Duskwood'


@pytest.mark.parametrize('case', ['other_asker', 'other_group', 'whisper', 'expired', 'topic_change', 'new_lookup'])
def test_followup_is_not_inherited(surfaces, case):
    with _in_scope():
        followup.remember('party', 'Tamsin', [QUEST], now=1000.0)
    if case == 'other_asker':
        with _in_scope():
            assert followup.resolve('party', 'Brannoc', 'where is he?', now=1001.0) == []
    elif case == 'other_group':
        with _in_scope(group=2):
            assert followup.resolve('party', 'Tamsin', 'where is he?', now=1001.0) == []
    elif case == 'whisper':
        with _in_scope(kind='bot_player_whisper'):
            assert followup.resolve('whisper', 'Tamsin', 'where is he?', now=1001.0) == []
    elif case == 'expired':
        with _in_scope():
            assert followup.resolve('party', 'Tamsin', 'where is he?', now=1000.0 + followup.TTL + 1) == []
    elif case == 'topic_change':
        with _in_scope():
            assert followup.resolve('party', 'Tamsin', 'anyone want to run deadmines', now=1001.0) == []
            assert followup.resolve('party', 'Tamsin', 'where is he?', now=1002.0) == []
    else:
        with _in_scope():
            assert followup.resolve('party', 'Tamsin', 'where is he?', intents=['x'], now=1001.0) == []


def test_followup_needs_an_audience_binding(surfaces):
    followup.remember('party', 'Tamsin', [QUEST])           # no dispatch context: nothing kept
    with _in_scope():
        assert followup.resolve('party', 'Tamsin', 'where is he?') == []


def test_followup_location_still_blocks_an_invented_landmark():
    record = Evidence('quest', 'server_data', 'found', {'followup': 'location', 'npc': 'Gryan Stoutmantle',
                                                         'spawn_zone': 'Westfall'}).render()
    assert factual.check('in westfall', record, 'where is he?') == ''
    assert factual.check('top of the tower at sentinel hill', record, 'where is he?') == 'unsupported_specific'


def test_followup_through_the_handler(surfaces):
    import chatter_knowledge

    class Reader:
        def query(self, sql, params=(), deadline=None):
            raise AssertionError('no database expected')

        def revision(self):
            return 'r'

        def close(self):
            pass
    # The route question: no start, so the record is partial and the fallback asks.
    config = dict(CONFIG, **{'LLMChatter.Knowledge.Enable': '1'})
    saved = chatter_knowledge._engine
    chatter_knowledge.configure(config, Reader())
    try:
        from chatter_knowledge import detect_intents
        from chatter_reply import generate_reactive_reply
        def event(line):
            return {'event_type': 'bot_group_player_msg',
                    'extra_data': {'group_id': 7, 'player_name': 'Tamsin', 'player_message': line}}
        with chatter_surfaces.dispatch_context(None, event('best way to darkshire?')):
            first = generate_reactive_reply(
                client=_client('south through duskwood'), config=config, speaker=SPEAKER, channel='party',
                asker='Tamsin', message='best way to darkshire?', intents=detect_intents('best way to darkshire?'),
                allow_fallback=True, metadata={})
        with chatter_surfaces.dispatch_context(None, event('stormwind')):
            second = generate_reactive_reply(
                client=_client('head south out of elwynn into duskwood'), config=config, speaker=SPEAKER,
                channel='party', asker='Tamsin', message='stormwind', intents=detect_intents('stormwind'),
                allow_fallback=True, metadata={})
    finally:
        chatter_knowledge._engine = saved
    assert first.fallback and first.message.endswith('where are you?')
    assert second.message == 'head south out of elwynn into duskwood' and second.stats.get('followup') == ['route']


# -- dungeon and zone levels -------------------------------------------------------------

class _Rows:
    def __init__(self, table):
        self.table = table

    def query(self, sql, params=(), deadline=None):
        for key, rows in self.table.items():
            if key in sql:
                return [dict(r) for r in rows]
        return []


def test_dungeon_levels_keep_entry_finder_and_progression_apart():
    from chatter_instances import lookup_dungeon
    reader = _Rows({'dungeon_access_template': [{'difficulty': 0, 'min_level': 10, 'max_level': 0}],
                    'lfgdungeons_dbc': []})
    record = lookup_dungeon(reader, 'Deadmines', None)[0]
    f = record.facts
    assert (f['entry_level'], f['finder_min'], f['finder_max'], f['finder_target']) == (10, 15, 25, 19)
    assert 'not checked' in f['personal_eligibility'] and 'progression_variant' not in f
    reader = _Rows({'dungeon_access_template': [], 'lfgdungeons_dbc': [
        {'name': "Onyxia's Lair (Vanilla)", 'MinLevel': 60, 'MaxLevel': 83, 'Target_Level': 60}]})
    ony = lookup_dungeon(reader, "Onyxia's Lair", None)[0].facts
    assert ony['finder_min'] == 80 and ony['progression_variant']['finder_min'] == 60


@pytest.mark.parametrize('text, kind', [
    ('how high for deadmines?', 'dungeon'), ('dm at 14 ok?', 'dungeon'), ('rfc lvl?', None),
    ('what lvl is westfall', 'zone_levels'), ('where should i level at 22?', 'zone_levels'),
    ('deadmines was fun', None),
])
def test_level_wording(text, kind):
    from chatter_knowledge import detect_intents
    got = [i.kind for i in detect_intents(text)]
    assert got == ([kind] if kind else [])


def test_dungeon_numbers_must_come_from_the_record():
    record = Evidence('dungeon', 'server_data', 'found', {'name': 'Deadmines', 'entry_level': 10, 'finder_min': 15,
                                                          'finder_max': 25, 'finder_target': 19}).render()
    assert factual.check('15-25 on the finder, entry at 10', record, 'how high for deadmines?') == ''
    assert factual.check('30-40', record, 'what lvl is deadmines') == 'unsupported_specific'


def test_zone_guidance_is_labelled_and_checked():
    from chatter_instances import lookup_zone_levels
    record = lookup_zone_levels({'level': 22})[0]
    assert record.facts['guidance'] and 'not realm data' in record.note
    text = record.render()
    # Corrected table (2026-11-29): The Barrens is 10-25; 12-19 matches no listed zone.
    assert factual.check('the barrens, it\'s 12-19', text, 'where should i level at 22?') == 'unsupported_specific'
    assert factual.check('the barrens, it\'s 10-25', text, 'where should i level at 22?') == ''


# -- boss loot lists -------------------------------------------------------------------

def test_boss_aliases():
    from chatter_instances import boss_aliases
    assert {'edwin vancleef', 'vancleef', 'vc'} <= boss_aliases('Edwin VanCleef')
    assert 'smite' in boss_aliases('Mr. Smite')


def test_boss_loot_item_names_are_checked():
    record = Evidence('loot', 'server_data', 'found', {'boss': 'Edwin VanCleef', 'direct_drops': [
        'Cruel Barb', 'Cape of the Brotherhood', "Corsair's Overshirt", 'Blackened Defias Armor']}).render()
    q = 'what does the last boss drop'
    assert factual.check('cape of the brotherhood and cruel barb', record, q) == ''
    assert factual.check('the vancleef helm and some boots', record, q) == 'unsupported_specific'
    assert factual.check('yeah the defias ring', '', 'does vc drop a ring?') == 'unsupported_premise'
