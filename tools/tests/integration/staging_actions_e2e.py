#!/usr/bin/env python3
"""Staging end-to-end check of requested bot actions (heal the requester, mage supplies).

Runs on the isolated staging stack used by staging_e2e.py (disposable MySQL on
3338, staging worldserver 8097 / authserver 3725, bridge from this worktree,
deterministic fake provider on 11479). A headless 3.3.5a client logs the
player in, groups two account bots, whispers them, and judges only what the
game itself reports:

- heals: SMSG_SPELLHEALLOG packets whose target is the player and caster the
  healer bot, plus the bot's outcome whisper;
- supplies: the trade window contents (SMSG_TRADE_STATUS_EXTENDED), the trade
  status (completed / canceled) and the player's saved bag counts before and
  after (.save, then item_instance in the disposable DB);
- every request row in llm_chatter_bot_actions and its recorded outcome.

The bot-action flag is switched on only in the staging config and restored
afterwards. Usage: python staging_actions_e2e.py [--stage C:\\WHE-Staging\\Chatter2]
"""

import argparse
import json
from pathlib import Path
import re
import sys
import time

import mysql.connector

HERE = Path(__file__).resolve().parent
TOOLS = HERE.parents[1]
sys.path.insert(0, str(HERE))
import staging_e2e as base  # noqa: E402
import wow_headless_client as wow  # noqa: E402

PLAYER = base.PLAYER                      # (2004, 'Test'), warrior 61
# Alliance like the player: whispers never cross factions. Paladin 80, no talents -> Holy (heal strategy).
HEALER = (4006, 'Tester')
MAGE = (2003, 'Auctioneer')               # mage on the same account (raised to 40 below for portals)
MAGE_LEVEL = 40
# Worgen warrior turned warlock in the disposable DB (worgen can be warlocks here).
WARLOCK = (20015, 'Worgenf')
DRUID = (6009, 'Druidtest')                 # night elf druid 60 (Mark of the Wild)
# Arcane Intellect r1-r3 for the mage, Mark of the Wild r1 and r7 for the druid.
BUFF_SPELLS = {MAGE[0]: (1459, 1460, 1461), DRUID[0]: (1126, 9885)}
# Create Healthstone r1 (Minor) and r8 (Fel); Soul Shard; Portal: Stormwind; Rune of Portals.
WARLOCK_SPELLS = (6201, 47878)
SOUL_SHARD, PORTAL_STORMWIND, RUNE_OF_PORTALS = 6265, 10059, 17032
HEALTHSTONES = {5512, 19004, 19005, 5511, 19006, 19007, 5509, 19008, 19009, 5510, 19010, 19011, 9421, 19012, 19013,
                22103, 22104, 22105, 36889, 36890, 36891, 36892, 36893, 36894}
# Conjure Water r1/r2 and Conjure Food r1/r2 (learned at 4/10 and 6/12).
MAGE_SPELLS = (5504, 5505, 587, 597)
# Holy Light r1/r13 and Flash of Light r1/r9 for the paladin healer.
HEALER_SPELLS = (635, 48782, 19750, 48785)
TEST_BAG = 4500  # Traveler's Backpack (16 slots)
FILLER = 2589  # Linen Cloth: fills free bag slots for the bags-full scenario
SQL = TOOLS.parent / 'data' / 'sql' / 'characters' / 'updates' / '20261201_bot_action_requests.sql'
FLAGS = {'LLMChatter.Whisper.Enable': '1', 'LLMChatter.Actions.Enable': '1'}


def db():
    conn = mysql.connector.connect(database='acore_characters', **base.DB)
    cur = conn.cursor(dictionary=True, buffered=True)
    cur.execute('SELECT @@port AS port, @@datadir AS datadir')
    ident = cur.fetchone()
    assert ident['port'] == 3338 and 'WHE-Staging' in ident['datadir'], f'not the disposable DB: {ident}'
    return conn, cur


def prepare_characters():
    conn, cur = db()
    sql = '\n'.join(line for line in SQL.read_text(encoding='utf-8').splitlines()
                    if not line.lstrip().startswith('--'))
    # The whole idempotent update, as the module applies it (table, channel column, event type).
    for statement in sql.split(';'):
        if statement.strip():
            cur.execute(statement)
            if cur.with_rows:
                cur.fetchall()
    guids = (PLAYER[0], HEALER[0], MAGE[0], WARLOCK[0], DRUID[0])
    cur.execute('UPDATE characters SET online=0 WHERE guid IN (%s, %s, %s, %s, %s)', guids)
    cur.execute('SELECT DISTINCT guid FROM group_member WHERE memberGuid IN (%s, %s, %s, %s, %s)', guids)
    for row in cur.fetchall():
        cur.execute('DELETE FROM group_member WHERE guid=%s', (row['guid'],))
        cur.execute('DELETE FROM `groups` WHERE guid=%s', (row['guid'],))
    cur.execute('UPDATE characters SET level=GREATEST(level, %s) WHERE guid=%s', (MAGE_LEVEL, MAGE[0]))
    cur.execute('UPDATE characters SET class=9 WHERE guid=%s', (WARLOCK[0],))
    for guid, spells in ((WARLOCK[0], WARLOCK_SPELLS), (MAGE[0], (PORTAL_STORMWIND,) + BUFF_SPELLS[MAGE[0]]),
                         (DRUID[0], BUFF_SPELLS[DRUID[0]])):
        for spell in spells:
            cur.execute('INSERT IGNORE INTO character_spell (guid, spell, specMask) VALUES (%s, %s, 255)', (guid, spell))
    # Reagents: soul shards for the warlock, runes for the mage (backpack slots 23-38).
    for owner, entry, count in ((WARLOCK[0], SOUL_SHARD, 1), (WARLOCK[0], SOUL_SHARD, 1), (WARLOCK[0], SOUL_SHARD, 1),
                                (MAGE[0], RUNE_OF_PORTALS, 5)):
        cur.execute("""SELECT COALESCE(SUM(ii.count), 0) AS n FROM character_inventory ci
                       JOIN item_instance ii ON ii.guid = ci.item WHERE ci.guid=%s AND ii.itemEntry=%s""",
                    (owner, entry))
        if entry == SOUL_SHARD and int(cur.fetchone()['n']) >= 3:
            continue
        if entry != SOUL_SHARD and int(cur.fetchone()['n']) >= count:
            continue
        cur.execute('SELECT slot FROM character_inventory WHERE guid=%s AND bag=0 AND slot BETWEEN 23 AND 38',
                    (owner,))
        used = {row['slot'] for row in cur.fetchall()}
        slot = next((slot for slot in range(23, 39) if slot not in used), None)
        assert slot is not None, f'no backpack slot for {entry} on {owner}'
        cur.execute('SELECT COALESCE(MAX(guid), 0) + 1 AS g FROM item_instance')
        item_guid = cur.fetchone()['g']
        cur.execute("""INSERT INTO item_instance (guid, itemEntry, owner_guid, count, enchantments, durability)
                       VALUES (%s, %s, %s, %s, '', 0)""", (item_guid, entry, owner, count))
        cur.execute('INSERT INTO character_inventory (guid, bag, slot, item) VALUES (%s, 0, %s, %s)',
                    (owner, slot, item_guid))
    for guid, spells in ((MAGE[0], MAGE_SPELLS), (HEALER[0], HEALER_SPELLS)):
        for spell in spells:
            cur.execute('INSERT IGNORE INTO character_spell (guid, spell, specMask) VALUES (%s, %s, 255)',
                        (guid, spell))
    # Start the mage without conjured supplies so the conjure path runs, and give the
    # player back the bag space earlier runs (conjured stacks, filler cloth) used up.
    for guid in (MAGE[0], PLAYER[0]):
        cur.execute("""DELETE ci, ii FROM character_inventory ci JOIN item_instance ii ON ii.guid = ci.item
                       JOIN acore_world.item_template it ON it.entry = ii.itemEntry
                       WHERE ci.guid = %s AND ((it.class = 0 AND (it.Flags & 2) <> 0) OR it.entry = %s)""",
                    (guid, FILLER))
    # Room for every accepted trade: an equipped 16-slot bag in the first bag slot (disposable DB).
    cur.execute('SELECT 1 FROM character_inventory WHERE guid=%s AND bag=0 AND slot=19', (PLAYER[0],))
    if cur.fetchone() is None:
        cur.execute('SELECT COALESCE(MAX(guid), 0) + 1 AS g FROM item_instance')
        item_guid = cur.fetchone()['g']
        cur.execute("""INSERT INTO item_instance (guid, itemEntry, owner_guid, count, enchantments, durability)
                       VALUES (%s, %s, %s, 1, '', 0)""", (item_guid, TEST_BAG, PLAYER[0]))
        cur.execute('INSERT INTO character_inventory (guid, bag, slot, item) VALUES (%s, 0, 19, %s)',
                    (PLAYER[0], item_guid))
    cur.execute('SELECT COALESCE(MAX(id), 0) AS m FROM llm_chatter_bot_actions')
    first_action = cur.fetchone()['m']
    conn.close()
    return first_action


def bag_counts():
    conn, cur = db()
    cur.execute("""SELECT ii.itemEntry AS entry, SUM(ii.count) AS n FROM character_inventory ci
                   JOIN item_instance ii ON ii.guid = ci.item WHERE ci.guid = %s GROUP BY ii.itemEntry""",
                (PLAYER[0],))
    counts = {row['entry']: int(row['n']) for row in cur.fetchall()}
    conn.close()
    return counts


def action_rows(first_action):
    conn, cur = db()
    cur.execute('SELECT id, event_id, bot_guid, channel, intent, supplies, status, outcome FROM llm_chatter_bot_actions '
                'WHERE id > %s ORDER BY id', (first_action,))
    rows = cur.fetchall()
    conn.close()
    return rows


def set_flags(conf_path):
    original = conf_path.read_text(encoding='utf-8')
    text = original
    for key, value in FLAGS.items():
        pattern = re.compile(rf'^{re.escape(key)}\s*=.*$', re.M)
        line = f'{key} = {value}'
        text = pattern.sub(line, text) if pattern.search(text) else text + f'\n{line}\n'
    conf_path.write_text(text, encoding='utf-8')
    return original


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--stage', default=r'C:\WHE-Staging\Chatter2')
    args = parser.parse_args()
    stage = Path(args.stage)
    username, password, _ = base.setup_db(stage)
    first_action = prepare_characters()
    stack = base.Stack(stage, logs='e2e-actions')
    conf = stack.bin / 'configs' / 'modules' / 'mod_llm_chatter.conf'
    original_conf = set_flags(conf)
    results = {}
    client = None

    def whisper_from(bot, text=None, kind='whisper'):
        return lambda l: (l['sender'] == bot[0] and l['type'] == kind
                          and (text is None or text in l['text'].casefold()))

    # Where the request is spoken -> (chat type to send, target, chat type the bot answers in).
    channels = {'whisper': (wow.CHAT_WHISPER, MAGE[1], 'whisper'), 'party': (wow.CHAT_PARTY, '', 'party'),
                'say': (wow.CHAT_SAY, '', 'say')}

    def record(name, ok, **info):
        results[name] = {'pass': bool(ok), **info}
        print(f"{name:28} {'PASS' if ok else 'FAIL'} {json.dumps(info, default=str)[:300]}", flush=True)

    def gm(command, wait=1.5):
        client.say(wow.CHAT_SAY, command)
        time.sleep(wait)

    def saved_counts():
        gm('.save', 2.5)
        return bag_counts()

    def drain_all():
        client.drain()
        client.take_heals()
        while not client.trade.empty():
            client.trade.get_nowait()

    def trade_flow(name, text, accept, expect_kinds, channel='whisper', bot=MAGE):
        send, target, answer = channels[channel]
        target = bot[1] if channel == 'whisper' else target
        drain_all()
        before = saved_counts()
        client.say(send, text, target)
        begun, seen = client.wait_trade(lambda t: t[0] == 'status' and t[1] == wow.TRADE_BEGIN, 60)
        if not begun:
            record(name, False, stage='no trade request', trade=seen)
            return
        client.begin_trade()
        # The notice is sent after every requested item is in the window; read the window's final state.
        notice, _ = client.wait_chat(whisper_from(bot, 'opening a trade', answer), 30)
        time.sleep(1)
        seen2 = []
        while not client.trade.empty():
            seen2.append(client.trade.get_nowait())
        offers = [t for t in seen2 if t[0] == 'items' and t[1]]
        items = offers[-1][2] if offers else []
        if accept:
            client.accept_trade()
            done, seen3 = client.wait_trade(lambda t: t[0] == 'status' and t[1] == wow.TRADE_COMPLETE, 20)
            reply, _ = client.wait_chat(whisper_from(bot, 'enjoy', answer), 15)
        else:
            client.cancel_trade()
            done, seen3 = client.wait_trade(lambda t: t[0] == 'status' and t[1] == wow.TRADE_CANCELED, 10)
            reply, _ = client.wait_chat(whisper_from(bot, 'canceled', answer), 15)
        after = saved_counts()
        gained = {entry: after.get(entry, 0) - before.get(entry, 0) for _, entry, _ in items}
        expected_delta = {entry: (count if accept else 0) for _, entry, count in items}
        ok = (len(items) == expect_kinds and done is not None and reply is not None
              and notice is not None and gained == expected_delta)
        record(name, ok, offered=items, gained=gained, notice=notice and notice['text'],
               reply=reply and reply['text'], trade_status=[t[1] for t in seen + seen2 + seen3 if t[0] == 'status'])

    try:
        stack.start('provider', [sys.executable, str(TOOLS / 'tests' / 'fake_chat_provider.py')], str(TOOLS))
        stack.start('authserver', [str(stack.bin / 'authserver.exe'), '-c', 'configs/authserver.conf'],
                    str(stack.bin))
        stack.start('worldserver', [str(stack.bin / 'worldserver.exe'), '-c', 'configs/worldserver.conf'],
                    str(stack.bin))
        assert base.wait_port(3725, 60), 'authserver did not listen'
        assert base.wait_port(8097, 900), 'worldserver did not listen'
        time.sleep(10)
        stack.bridge(conf)

        key, address, realm_id = wow.authenticate('127.0.0.1', 3725, username, password)
        host, port = address.split(':')
        client = wow.WorldClient('127.0.0.1', int(port), username, key, realm_id)
        client.login(PLAYER[1])
        time.sleep(5)
        for bot in (HEALER, MAGE, WARLOCK):
            client.say(wow.CHAT_SAY, f'.playerbots bot add {bot[1]}')
            time.sleep(8)
            client.invite(bot[1])
            time.sleep(6)
        # A real player sets a companion's role with a Playerbots command; chatter never sees it.
        client.say(wow.CHAT_WHISPER, 'co +heal,-dps', HEALER[1])
        time.sleep(3)
        # Bring both bots next to the player (trade distance) and let party buffs settle.
        for bot in (HEALER, MAGE, WARLOCK):
            gm(f'.summon {bot[1]}', 3)
        time.sleep(15)
        drain_all()
        record('setup', True, actions_from=first_action)

        # 1. Heal while injured: the healer's heals must land on the player.
        client.select(client.guid)
        gm('.damage 40 pct', 2)
        client.take_heals()
        client.say(wow.CHAT_WHISPER, 'Can you top me off?', HEALER[1])
        reply, seen = client.wait_chat(whisper_from(HEALER, 'topped off'), 45)
        heals = [h for h in client.take_heals() if h['caster'] == HEALER[0]]
        record('heal_injured', reply is not None and heals and sum(h['effective'] for h in heals) > 0,
               reply=reply and reply['text'], heals=heals,
               heard=[l['text'][:80] for l in seen if l['sender'] == HEALER[0]])

        # 2. Same request at full health: no cast.
        time.sleep(6)  # whisper cooldown
        client.say(wow.CHAT_WHISPER, 'Can you top me off?', HEALER[1])
        reply, seen = client.wait_chat(whisper_from(HEALER, 'already at full health'), 30)
        time.sleep(3)
        heals = [h for h in client.take_heals() if h['caster'] == HEALER[0]]
        record('heal_already_full', reply is not None and not heals, reply=reply and reply['text'], heals=heals)

        # 3. Unsupported bot: a heal request to the mage never casts.
        time.sleep(6)
        client.say(wow.CHAT_WHISPER, 'Can you top me off?', MAGE[1])
        reply, _ = client.wait_chat(whisper_from(MAGE, 'not set up to heal'), 30)
        record('unsupported_bot', reply is not None, reply=reply and reply['text'])

        # 4. Not a request: no trade, no row.
        time.sleep(6)
        drain_all()
        rows_before = len(action_rows(first_action))
        client.say(wow.CHAT_WHISPER, "I've got water, thanks", MAGE[1])
        trade, _ = client.wait_trade(lambda t: t[0] == 'status' and t[1] == wow.TRADE_BEGIN, 15)
        record('statement_no_action', trade is None and len(action_rows(first_action)) == rows_before)

        # 5-7. Supplies through the normal trade window.
        time.sleep(6)
        trade_flow('water_accepted', 'Got any water?', True, 1)
        time.sleep(6)
        trade_flow('food_canceled', 'Can I get food?', False, 1)
        time.sleep(6)
        trade_flow('food_and_water_accepted', 'Could I get food and water?', True, 2)

        # 8. Duplicate delivery: a second row for the same running request is never executed.
        time.sleep(6)
        drain_all()
        client.say(wow.CHAT_WHISPER, 'Got any water?', MAGE[1])
        begun, _ = client.wait_trade(lambda t: t[0] == 'status' and t[1] == wow.TRADE_BEGIN, 60)
        conn, cur = db()
        cur.execute('SELECT * FROM llm_chatter_bot_actions WHERE id > %s ORDER BY id DESC LIMIT 1', (first_action,))
        last = cur.fetchone()
        cur.execute("""INSERT INTO llm_chatter_bot_actions
                       (event_id, requester_guid, bot_guid, audience, intent, supplies, expires_at)
                       VALUES (%s, %s, %s, %s, %s, %s, NOW(6) + INTERVAL 15 SECOND)""",
                    (last['event_id'] + 1_000_000, last['requester_guid'], last['bot_guid'], last['audience'],
                     last['intent'], last['supplies']))
        dup_id = cur.lastrowid
        conn.close()
        if begun:
            client.begin_trade()
        time.sleep(4)
        second, _ = client.wait_trade(lambda t: t[0] == 'status' and t[1] == wow.TRADE_BEGIN, 6)
        client.cancel_trade()
        time.sleep(4)
        dup = next((r for r in action_rows(first_action) if r['id'] == dup_id), {})
        record('duplicate_row_ignored', begun is not None and second is None and dup.get('outcome') == 'duplicate',
               duplicate_row=dup)

        # 9-13. The same requests in party chat and /say: the bot that can serve them acts and
        # answers in the channel the request was made in.
        def heal_flow(name, channel, text):
            send, _, answer = channels[channel]
            time.sleep(6)
            drain_all()
            client.select(client.guid)
            gm('.damage 40 pct', 2)
            client.take_heals()
            client.say(send, text, HEALER[1] if channel == 'whisper' else '')
            reply, seen = client.wait_chat(whisper_from(HEALER, 'topped off', answer), 45)
            heals = [h for h in client.take_heals() if h['caster'] == HEALER[0]]
            record(name, reply is not None and heals and sum(h['effective'] for h in heals) > 0,
                   reply=reply and reply['text'], heals=heals,
                   heard=[f"{l['type']}:{l['text'][:60]}" for l in seen if l['sender'] in (HEALER[0], MAGE[0])])

        heal_flow('party_heal_unaddressed', 'party', 'can you top me off?')
        time.sleep(6)
        trade_flow('party_water_to_group', 'anyone got water?', True, 1, channel='party')
        time.sleep(6)
        drain_all()
        rows_before = len(action_rows(first_action))
        client.say(wow.CHAT_PARTY, "I've got water, thanks")
        trade, _ = client.wait_trade(lambda t: t[0] == 'status' and t[1] == wow.TRADE_BEGIN, 15)
        record('party_statement_no_action', trade is None and len(action_rows(first_action)) == rows_before)
        time.sleep(6)
        trade_flow('say_named_food', f'{MAGE[1]}, can I get food?', True, 1, channel='say')
        heal_flow('say_heal_unaddressed', 'say', 'can you top me off?')
        rows = action_rows(first_action)
        channels_seen = sorted({r['channel'] for r in rows})
        record('rows_carry_channel', channels_seen == ['party', 'say', 'whisper'], channels=channels_seen)

        # 14-19. Warlock healthstones and mage portals.
        def reply_check(name, bot, channel, text, expect, timeout=30, no_trade=True):
            send, target, answer = channels[channel]
            time.sleep(6)
            drain_all()
            client.say(send, text, bot[1] if channel == 'whisper' else '')
            reply, seen = client.wait_chat(whisper_from(bot, expect, answer), timeout)
            trade = None
            if no_trade:
                trade, _ = client.wait_trade(lambda t: t[0] == 'status' and t[1] == wow.TRADE_BEGIN, 2)
            record(name, reply is not None and trade is None, reply=reply and reply['text'],
                   heard=[f"{l['type']}:{l['text'][:60]}" for l in seen if l['sender'] == bot[0]])

        time.sleep(6)
        trade_flow('healthstone_accepted', 'can I get a healthstone?', True, 1, bot=WARLOCK)
        stone = results['healthstone_accepted'].get('offered') or []
        results['healthstone_accepted']['is_healthstone'] = bool(stone) and stone[0][1] in HEALTHSTONES
        results['healthstone_accepted']['pass'] &= results['healthstone_accepted']['is_healthstone']
        reply_check('healthstone_only_one', WARLOCK, 'whisper', 'cookie pls', 'only carry one', timeout=40)
        reply_check('portal_party_stormwind', MAGE, 'party', 'port to sw?', 'portal to stormwind is up', timeout=45)
        reply_check('portal_where', MAGE, 'whisper', 'portal?', 'where do you want')
        reply_check('portal_wrong_faction', MAGE, 'whisper', 'port to org?', "can't open a portal there")
        reply_check('healthstone_to_mage', MAGE, 'say', f'{MAGE[1]}, can I get a healthstone?',
                    "can't make healthstones")

        # 20-24. Buffs (no paladin blessings). The druid joins only now: its normal party
        # healing would otherwise heal the player before the heal scenarios ask. The player
        # turns off the bots' own buff loops (a Playerbots command) and clears their auras, so
        # the requested buff, not the loop, is what lands.
        client.say(wow.CHAT_SAY, f'.playerbots bot add {DRUID[1]}')
        time.sleep(8)
        client.invite(DRUID[1])
        time.sleep(6)
        gm(f'.summon {DRUID[1]}', 3)
        for bot in (MAGE, DRUID):
            client.say(wow.CHAT_WHISPER, 'nc -buff', bot[1])
            time.sleep(2)
        time.sleep(5)
        client.select(client.guid)
        gm('.unaura all', 2)
        reply_check('buff_ai_whisper', MAGE, 'whisper', 'can I get AI?', 'there you go')
        reply_check('buff_ai_already', MAGE, 'whisper', 'int pls', 'already have that')
        client.select(client.guid)
        gm('.unaura all', 2)
        reply_check('buff_motw_party', DRUID, 'party', 'motw pls', 'there you go')
        reply_check('buff_fort_asked_of_mage', MAGE, 'whisper', 'Fort me, please', "can't cast that one")
        time.sleep(6)
        drain_all()
        rows_before = len(action_rows(first_action))
        client.say(wow.CHAT_PARTY, 'can I get kings?')
        time.sleep(12)
        record('blessing_no_action', len(action_rows(first_action)) == rows_before)

        # 25. Inventory failure: with no free bag slot the mage refuses before opening a trade.
        time.sleep(6)
        drain_all()
        gm('.save', 2.5)
        conn, cur = db()
        cur.execute('SELECT COUNT(*) AS n FROM character_inventory WHERE guid=%s AND bag=0 AND slot BETWEEN 23 AND 38',
                    (PLAYER[0],))
        free = 16 - cur.fetchone()['n']
        cur.execute("""SELECT ci.item, it.ContainerSlots FROM character_inventory ci
                       JOIN item_instance ii ON ii.guid = ci.item JOIN acore_world.item_template it ON it.entry = ii.itemEntry
                       WHERE ci.guid=%s AND ci.bag=0 AND ci.slot BETWEEN 19 AND 22""", (PLAYER[0],))
        for bag in cur.fetchall():
            cur.execute('SELECT COUNT(*) AS n FROM character_inventory WHERE guid=%s AND bag=%s', (PLAYER[0], bag['item']))
            free += int(bag['ContainerSlots']) - cur.fetchone()['n']
        bags = 0
        conn.close()
        for _ in range(free):
            gm(f'.additem {FILLER} 20', 1)  # a full stack per free slot
        client.say(wow.CHAT_WHISPER, 'Got any water?', MAGE[1])
        reply, _ = client.wait_chat(whisper_from(MAGE, 'bags are full'), 60)
        trade, _ = client.wait_trade(lambda t: t[0] == 'status' and t[1] == wow.TRADE_BEGIN, 3)
        record('bags_full_refused', not bags and reply is not None and trade is None,
               filled_slots=free, reply=reply and reply['text'])
    except Exception as exc:
        results['error'] = f'{type(exc).__name__}: {exc}'
        print('ERROR', results['error'], flush=True)
    finally:
        if client:
            client.close()
        time.sleep(3)
        rows = []
        try:
            rows = action_rows(first_action)
        except Exception as exc:
            rows = [{'error': str(exc)}]
        stack.stop_all()
        conf.write_text(original_conf, encoding='utf-8')
    out = stack.logs / 'actions_result.json'
    out.write_text(json.dumps({'results': results, 'action_rows': rows}, indent=2, default=str), encoding='utf-8')
    print('action rows:')
    for row in rows:
        print('  ', row)
    print('report:', out)


if __name__ == '__main__':
    main()
