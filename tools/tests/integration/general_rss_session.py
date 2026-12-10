#!/usr/bin/env python3
"""Staging General + RSS session with a real client (synthetic feed; staging only).

1. Back up the staging worldserver module configs and set staging-only values:
   random-bot autologin (40 bots), ambient trigger every 20 s at 100 %, RSS on
   with the loopback fixture feed (one fresh realm-relevant story), real or fake
   provider. Originals are restored at the end.
2. Log the player in, teleport to the zone with the most same-faction random
   bots, join that zone's General channel.
3. Quiet phase: listen. Busy phase: the player chats every 12 s (with one
   question). Quiet again: listen.
4. Report every General line the client received (time, phase, sender), the
   database rows behind them (delivered / drop reason) and which lines carried
   the RSS story (request-log metadata), and the fixture fetch log.
"""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import mysql.connector  # noqa: E402
import staging_e2e as e2e  # noqa: E402
import wow_headless_client as wow  # noqa: E402

FEED_PATH = '/wow.xml'
STORY = {'title': 'World of Warcraft patch 3.3.5 anniversary event adds a new raid tier',
         'summary': 'Blizzard confirms the anniversary raid opens next week.', 'source': 'Realm News',
         'link': 'https://news.realm-news.example/wow-anniversary-raid', 'age_hours': 2}
BUSY_LINES = ['anyone running deadmines soon', 'need 2 more for vc', 'whats the best way to get to redridge from here?',
              'ok heading out', 'lol the defias are everywhere', 'nvm found a group', 'thanks all', 'brb']
ALLIANCE = (1, 3, 4, 7, 11)


def set_keys(path, values):
    text = path.read_text(encoding='utf-8', errors='replace')
    for key, value in values.items():
        pattern = re.compile(r'^\s*' + re.escape(key) + r'\s*=.*$', re.M)
        if pattern.search(text):
            text = pattern.sub(f'{key} = {value}', text, count=1)
        else:
            text += f'\n{key} = {value}\n'
    path.write_text(text, encoding='utf-8')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--stage', default=r'C:\WHE-Staging\Chatter2')
    parser.add_argument('--model', default='gpt-6-luna')
    parser.add_argument('--real-provider', action='store_true')
    parser.add_argument('--max-requests', type=int, default=120)
    parser.add_argument('--quiet1', type=int, default=300)
    parser.add_argument('--busy', type=int, default=150)
    parser.add_argument('--quiet2', type=int, default=240)
    args = parser.parse_args()
    stage = Path(args.stage)
    real = bool(args.real_provider and os.environ.get('OPENAI_API_KEY'))
    tools = e2e.TOOLS
    ledger = batch = None
    if real:
        import paid_budget
        ledger, batch = paid_budget.Ledger(), f'general_rss_session-{int(time.time())}'
        print(f'reserved ${ledger.reserve(batch, args.model, args.max_requests, 6000, 400):.4f}', flush=True)
    username, password, first_event = e2e.setup_db(stage)
    stack = e2e.Stack(stage, logs='genrss')
    logs = stack.logs
    conf_dir = stack.bin / 'configs' / 'modules'
    world_conf, bots_conf = conf_dir / 'mod_llm_chatter.conf', conf_dir / 'playerbots.conf'
    backups = {p: stage / 'state' / f'{p.name}.bak-genrss' for p in (world_conf, bots_conf)}
    for source, backup in backups.items():
        shutil.copy2(source, backup)
    result = {'mode': 'real provider (metering proxy)' if real else 'fake provider', 'phases': {}}
    client = None
    request_log = logs / 'llm_requests.jsonl'
    if request_log.exists():
        request_log.unlink()
    rss_db = stage / 'state' / 'rss_genrss.sqlite3'
    if rss_db.exists():
        rss_db.unlink()
    try:
        # Playerbots.* keys (#2854). Min = Max keeps the bot count constant, which is what the removed
        # AiPlayerbot.EnablePeriodicOnlineOffline = 0 (#2774) used to ensure.
        set_keys(bots_conf, {'Playerbots.RandomBotAutologin': '1', 'Playerbots.MinRandomBots': '40',
                             'Playerbots.MaxRandomBots': '40', 'Playerbots.RandomBotsPerInterval': '40'})
        set_keys(world_conf, {'LLMChatter.TriggerChance': '100', 'LLMChatter.CityTriggerChance': '100',
                              'LLMChatter.TriggerIntervalSeconds': '20', 'LLMChatter.ConversationChance': '0',
                              'LLMChatter.GeneralChat.ReactionChance': '40',
                              'LLMChatter.GeneralChat.QuestionChance': '100',
                              'LLMChatter.GeneralChannel.HumanQuietSeconds': '60',
                              'LLMChatter.CapitalTemplateChance': '0',
                              'LLMChatter.CityConversationChance': '0'})
        scenario = logs / 'rss_scenario.json'
        scenario.write_text(json.dumps({'feeds': {
            FEED_PATH: {'title': 'Realm News', 'items': [STORY]},
            '/tech.xml': {'title': 'Tech Wire', 'items': [{'title': 'New computer processors promise better gaming battery life',
                                                           'summary': 'Benchmarks show longer sustained performance.',
                                                           'source': 'Tech Wire', 'link': 'https://tech.example.org/chips',
                                                           'age_hours': 3}]},
            '/ent.xml': {'title': 'Screen Report', 'items': [{'title': 'Warcraft film sequel enters early development',
                                                              'summary': 'The studio confirmed a writer is attached.',
                                                              'source': 'Screen Report',
                                                              'link': 'https://screen.example.org/warcraft-film',
                                                              'age_hours': 4}]}}}),
                            encoding='utf-8')
        stack.start('rssfixture', [sys.executable, '-u', str(tools / 'tests' / 'rss_fixture_server.py'),
                                   '--port', '11480', '--scenario', str(scenario)], str(tools))
        if real:
            stack.start('provider', [sys.executable, '-u', str(tools / 'tests' / 'metering_proxy.py'),
                                     '--max-requests', str(args.max_requests)], str(tools))
        else:
            stack.start('provider', [sys.executable, str(tools / 'tests' / 'fake_chat_provider.py')], str(tools))
        stack.start('authserver', [str(stack.bin / 'authserver.exe'), '-c', 'configs/authserver.conf'], str(stack.bin))
        stack.start('worldserver', [str(stack.bin / 'worldserver.exe'), '-c', 'configs/worldserver.conf'],
                    str(stack.bin))
        assert e2e.wait_port(3725, 60) and e2e.wait_port(8097, 900), 'servers did not listen'
        time.sleep(10)
        derived = stage / 'state' / 'bridge_genrss.conf'
        overrides = ['', '# general_rss_session overrides', 'LLMChatter.Provider = openai',
                     f'LLMChatter.Model = {args.model}',
                     'LLMChatter.OpenAI.ApiKey =' if real else 'LLMChatter.OpenAI.ApiKey = staging-fixture-not-a-key',
                     'LLMChatter.OpenAI.ReasoningEffort =',
                     'LLMChatter.RSS.Enable = 1', 'LLMChatter.RSS.Feeds = gaming::http://feeds.realm-news.example/wow.xml|technology::http://feeds.tech-wire.example/tech.xml|entertainment::http://feeds.screen-report.example/ent.xml',
                     'LLMChatter.RSS.TopicChance = 100', 'LLMChatter.RSS.RefreshMinutes = 5',
                     f'LLMChatter.RSS.Path = {rss_db}', 'LLMChatter.RequestLog.Enable = 1',
                     f'LLMChatter.RequestLog.Path = {request_log}', '']
        derived.write_text(world_conf.read_text(encoding='utf-8') + '\n'.join(overrides), encoding='utf-8')
        os.environ['OPENAI_BASE_URL'] = 'http://127.0.0.1:11479/v1'
        os.environ['RSS_FIXTURE_PORT'] = '11480'
        log = logs / 'bridge.log'
        offset = log.stat().st_size if log.exists() else 0
        stack.start('bridge', [sys.executable, '-B', str(HERE / 'rss_staging_bridge.py'), '--config', str(derived)],
                    str(tools))
        started = time.time()
        while time.time() - started < 240:
            with open(log, 'rb') as handle:
                handle.seek(offset)
                if b'validation errors' in handle.read():
                    break
            time.sleep(1)
        db = mysql.connector.connect(database='acore_characters', autocommit=True, **{k: v for k, v in e2e.DB.items()
                                                                                       if k != 'autocommit'})
        cur = db.cursor(dictionary=True, buffered=True)
        # Wait for random bots.
        bots_online = 0
        for _ in range(60):
            cur.execute('SELECT COUNT(*) n FROM characters WHERE online = 1 AND guid <> %s', (e2e.PLAYER[0],))
            bots_online = cur.fetchone()['n']
            if bots_online >= 25:
                break
            time.sleep(10)
        result['bots_online'] = bots_online
        result['step'] = 'login'
        for attempt in range(3):
            try:
                key, address, realm = wow.authenticate('127.0.0.1', 3725, username, password, timeout=60)
                client = wow.WorldClient('127.0.0.1', int(address.split(':')[1]), username, key, realm, timeout=60)
                client.login(e2e.PLAYER[1], timeout=180)
                break
            except Exception as exc:  # the realm is busy logging bots in
                result[f'login_attempt_{attempt}'] = f'{type(exc).__name__}: {exc}'
                if client:
                    client.close()
                    client = None
                time.sleep(30)
        if client is None:
            raise RuntimeError('player login failed')
        result['step'] = 'zone'
        time.sleep(5)
        # Goldshire (Elwynn Forest): not a capital, so no zero-token city templates.
        pending_channel = []

        def command(text, wait=4):
            client.say(wow.CHAT_SAY, text)
            _, seen = client.wait_chat(lambda l: False, wait)
            pending_channel.extend(l for l in seen if l['type'] == 'channel' and l['sender'] != client.guid)
            return [l['text'][:120] for l in seen if l['type'] == 'system']
        # Teleport commands are refused on this realm (.tele/.go silent); the player logs
        # in at Stormwind, so bots are summoned there and city templates are off.
        # Join General before anything else happens, so no early line (RSS) is missed.
        client.join_channel('General - Stormwind City', 1)
        time.sleep(2)
        t_join = time.time()
        result['gm'] = {'gps': command('.gps', 4)}
        cur.execute(f"""SELECT c.name FROM characters c LEFT JOIN group_member g ON g.memberGuid = c.guid
                        WHERE c.online = 1 AND c.guid <> %s AND c.race IN {ALLIANCE} AND g.memberGuid IS NULL
                        AND c.level >= 10 ORDER BY c.guid LIMIT 3""", (e2e.PLAYER[0],))
        summoned = [row['name'] for row in cur.fetchall()]
        result['gm']['summon'] = {name: command(f'.summon {name}', 4) for name in summoned}
        time.sleep(10)
        sys.path.insert(0, str(tools))
        cur.execute('SELECT zone FROM characters WHERE guid = %s', (e2e.PLAYER[0],))
        zone_name = 'Stormwind City'
        result['zone'] = {'name': zone_name, 'summoned_bots': summoned}
        if not summoned:
            raise RuntimeError('no same-faction random bots online')
        channel = f'General - {zone_name}'
        result['channel'] = channel
        t0 = t_join
        early = []
        while True:  # lines that arrived while bots were being summoned
            line, _ = client.wait_chat(lambda l: l['type'] == 'channel', 0.2)
            if not line:
                break
            if line['sender'] != client.guid:
                early.append({'t': round(line['at'] - t0, 1), 'channel': line['channel'], 'sender': line['sender'],
                              'text': line['text']})
        early = [{'t': round(l['at'] - t0, 1), 'channel': l['channel'], 'sender': l['sender'], 'text': l['text']}
                 for l in pending_channel] + early
        result['phases']['joining'] = {'seconds': round(time.time() - t0, 1), 'heard': early, 'player_said': []}

        def listen(seconds, phase, say=None):
            heard, said = [], []
            end = time.time() + seconds
            next_say = time.time() + 5
            index = 0
            while time.time() < end:
                if say and time.time() >= next_say and index < len(say):
                    client.say(wow.CHAT_CHANNEL, say[index], channel)
                    said.append({'t': round(time.time() - t0, 1), 'text': say[index]})
                    index += 1
                    next_say = time.time() + 12
                line, _ = client.wait_chat(lambda l: l['type'] == 'channel', 1)
                if line and line['sender'] != client.guid:
                    heard.append({'t': round(line['at'] - t0, 1), 'channel': line['channel'],
                                  'sender': line['sender'], 'text': line['text']})
            result['phases'][phase] = {'seconds': seconds, 'heard': heard, 'player_said': said}

        listen(args.quiet1, 'quiet_1')
        listen(args.busy, 'busy', BUSY_LINES)
        listen(args.quiet2, 'quiet_2')
        cur.execute("""SELECT m.id, m.bot_name, m.message, m.channel, m.delivery_reason, m.delivered, m.drop_reason,
                              m.deliver_at, m.delivered_at, e.event_type, m.queue_id
                       FROM llm_chatter_messages m LEFT JOIN llm_chatter_events e ON e.id = m.event_id
                       WHERE m.channel = 'general' AND (m.event_id > %s OR m.queue_id IS NOT NULL)
                         AND m.deliver_at >= FROM_UNIXTIME(%s) ORDER BY m.id""", (first_event, int(t0) - 60))
        result['general_rows'] = cur.fetchall()
        db.close()
    except Exception as exc:
        import traceback
        result['error'] = f'{type(exc).__name__}: {exc}'
        result['traceback'] = traceback.format_exc()[-600:]
    finally:
        if client:
            client.close()
        time.sleep(2)
        stack.stop_all()
        stack.stop('rssfixture')
        for source, backup in backups.items():
            shutil.copy2(backup, source)
        result['configs_restored'] = all(source.read_bytes() == backup.read_bytes() for source, backup in backups.items())
    # RSS-bearing generations (request-log metadata) and fixture fetches.
    rss_lines = []
    if request_log.exists():
        for line in request_log.read_text(encoding='utf-8', errors='replace').splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if entry.get('rss_article_id'):
                rss_lines.append({'label': entry.get('label'), 'article': entry['rss_article_id'][:8],
                                  'response': str(entry.get('response') or '')[:200]})
    result['rss_generations'] = rss_lines
    fixture_log = logs / 'rssfixture.log'
    result['fixture_fetches'] = (fixture_log.read_text(encoding='utf-8', errors='replace').count('fixture ')
                                 if fixture_log.exists() else 0)
    if real:
        meter = []
        provider_log = logs / 'provider.log'
        if provider_log.exists():
            meter = [json.loads(l[6:]) for l in provider_log.read_text(encoding='utf-8', errors='replace').splitlines()
                     if l.startswith('meter ')]
            provider_log.unlink()
        for m in meter:
            if m.get('status') == 200:
                ledger.record(batch, args.model, m.get('prompt_tokens') or 0, m.get('completion_tokens') or 0)
        result['requests'] = len(meter)
        result['budget'] = ledger.settle(batch)
    out = logs / 'genrss_result.json'
    out.write_text(json.dumps(result, indent=2, default=str), encoding='utf-8')
    print(json.dumps({k: v for k, v in result.items() if k not in ('general_rows', 'phases')}, default=str)[:3000])
    for phase, data in result['phases'].items():
        print(phase, 'heard', len(data['heard']), 'said', len(data['player_said']))


if __name__ == '__main__':
    main()
