#!/usr/bin/env python3
"""Staging raid-forming session with a real client (Chatter 2.0 crowd limits).

The player logs in, adds every same-faction account bot, fills the party,
converts it to a raid and invites the rest, then records every bot line the
client receives for 75 s, and the event/message rows behind them. With
``--real-provider`` the bridge uses the real OpenAI endpoint through the
metering proxy (paid, capped, ledger-booked); otherwise the fixture provider.

The staging account has 6 other characters (5 Alliance), so this is a
6-member raid: the largest this disposable realm supports (random-bot
autologin is off).
"""

import argparse
import json
import os
from pathlib import Path
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import mysql.connector  # noqa: E402
import staging_e2e as e2e  # noqa: E402
import wow_headless_client as wow  # noqa: E402

BOTS = ['Worgentest', 'Worgenf', 'Tester', 'Druidtest', 'Auctioneer']


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--stage', default=r'C:\WHE-Staging\Chatter2')
    parser.add_argument('--model', default='gpt-6-luna')
    parser.add_argument('--real-provider', action='store_true')
    parser.add_argument('--max-requests', type=int, default=60)
    args = parser.parse_args()
    stage = Path(args.stage)
    real = bool(args.real_provider and os.environ.get('OPENAI_API_KEY'))
    ledger = batch = None
    if real:
        import paid_budget
        ledger, batch = paid_budget.Ledger(), f'raid_session-{args.model}-{int(time.time())}'
        print(f'reserved ${ledger.reserve(batch, args.model, args.max_requests, 6000, 400):.4f}', flush=True)
    username, password, first_event = e2e.setup_db(stage)
    stack = e2e.Stack(stage, logs='raid')
    provider_log = stack.logs / 'provider.log'
    offset = provider_log.stat().st_size if provider_log.exists() else 0
    tools = e2e.TOOLS
    if real:
        stack.start('provider', [sys.executable, '-u', str(tools / 'tests' / 'metering_proxy.py'),
                                 '--max-requests', str(args.max_requests)], str(tools))
    else:
        stack.start('provider', [sys.executable, str(tools / 'tests' / 'fake_chat_provider.py')], str(tools))
    stack.start('authserver', [str(stack.bin / 'authserver.exe'), '-c', 'configs/authserver.conf'], str(stack.bin))
    stack.start('worldserver', [str(stack.bin / 'worldserver.exe'), '-c', 'configs/worldserver.conf'], str(stack.bin))
    result = {'mode': 'real provider (metering proxy)' if real else 'fake provider', 'model': args.model}
    client = None
    try:
        assert e2e.wait_port(3725, 60) and e2e.wait_port(8097, 900), 'servers did not listen'
        time.sleep(10)
        os.environ['OPENAI_BASE_URL'] = 'http://127.0.0.1:11479/v1'
        main_conf = stack.bin / 'configs' / 'modules' / 'mod_llm_chatter.conf'
        derived = stage / 'state' / 'bridge_raid.conf'
        derived.write_text(main_conf.read_text(encoding='utf-8') + '\n'.join([
            '', '# raid_session overrides', 'LLMChatter.Provider = openai', f'LLMChatter.Model = {args.model}',
            'LLMChatter.OpenAI.ApiKey =' if real else 'LLMChatter.OpenAI.ApiKey = staging-fixture-not-a-key',
            'LLMChatter.OpenAI.ReasoningEffort =', '']), encoding='utf-8')
        stack.bridge(derived)
        key, address, realm = wow.authenticate('127.0.0.1', 3725, username, password)
        client = wow.WorldClient('127.0.0.1', int(address.split(':')[1]), username, key, realm)
        client.login(e2e.PLAYER[1])
        time.sleep(5)
        client.drain()
        for name in BOTS:
            client.say(wow.CHAT_SAY, f'.playerbots bot add {name}')
            time.sleep(3)
        time.sleep(10)
        client.drain()
        started = time.time()
        joins = []
        for index, name in enumerate(BOTS):
            if index == 4:
                client.raid_convert()
                time.sleep(2)
            client.invite(name)
            joins.append({'bot': name, 't': round(time.time() - started, 1)})
            time.sleep(2)
        heard = []
        deadline = time.time() + 75
        while time.time() < deadline:
            line, _ = client.wait_chat(lambda l: l['type'] in ('party', 'raid', 'party_leader', 'raid_leader')
                                       and l['sender'] != client.guid, 2)
            if line:
                heard.append({'t': round(line['at'] - started, 1), 'type': line['type'], 'text': line['text']})
        result.update(joins=joins, heard=heard)
    except Exception as exc:
        result['error'] = f'{type(exc).__name__}: {exc}'
    finally:
        if client:
            client.close()
        time.sleep(3)
        db = mysql.connector.connect(database='acore_characters', **e2e.DB)
        cur = db.cursor(dictionary=True, buffered=True)
        cur.execute('SELECT e.event_type, e.status, COUNT(*) n FROM llm_chatter_events e WHERE e.id > %s '
                    'GROUP BY 1, 2 ORDER BY 3 DESC', (first_event,))
        result['events'] = cur.fetchall()
        cur.execute('SELECT m.delivery_reason, m.delivered, m.drop_reason, COUNT(*) n FROM llm_chatter_messages m '
                    'WHERE m.event_id > %s GROUP BY 1, 2, 3', (first_event,))
        result['messages'] = cur.fetchall()
        db.close()
        stack.stop_all()
        if real:
            with open(provider_log, 'rb') as handle:
                handle.seek(offset)
                meter = [json.loads(l[6:]) for l in handle.read().decode('utf-8', 'replace').splitlines()
                         if l.startswith('meter ')]
            for m in meter:
                if m.get('status') == 200:
                    ledger.record(batch, args.model, m.get('prompt_tokens') or 0, m.get('completion_tokens') or 0)
            result['requests'] = len(meter)
            result['budget'] = ledger.settle(batch)
    out = stack.logs / 'raid_result.json'
    out.write_text(json.dumps(result, indent=2, default=str), encoding='utf-8')
    print(json.dumps(result, default=str)[:3000])


if __name__ == '__main__':
    main()
