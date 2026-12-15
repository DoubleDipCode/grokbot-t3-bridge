#!/usr/bin/env python3
"""Atoll-first delivery (docs/atoll.md) against a fake Atoll and a fake webhook on loopback.

Covers: off sends nothing to Atoll; shadow posts direct and a deliver:false copy; live success
posts nothing direct; error, timeout and no_route post direct and spool; a lost response gives a
duplicate with the same id; the spool replays with fallback_delivered; a refused event is not
spooled; the .atoll marker and .atoll-status win over the old names; no local path or key leaks.
"""
import http.server
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import uuid

REPO = Path(__file__).resolve().parents[1]
KEY = 'sk_test_fake_key_not_real'
atoll_events, direct, report = [], [], {}
wakes = []
direct_entered, release_direct = threading.Event(), threading.Event()
mode = {'atoll': 'forward'}


class Handler(http.server.BaseHTTPRequestHandler):
    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        assert self.headers['Authorization'] == 'Bearer ' + KEY
        self.reply(200, report)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.path == '/callback':
            direct.append(body)
            if mode.get('block_direct'):
                direct_entered.set()
                assert release_direct.wait(15), 'direct response not released'
            code = mode.get('direct', 200)
            if 200 <= code < 300:
                wakes.append(body.get('atoll', {}).get('event_id'))
            return self.reply(code, {})
        assert self.path == '/api/orgs/org-1/agent-events', self.path
        assert self.headers['Authorization'] == 'Bearer ' + KEY
        how = mode['atoll']
        atoll_events.append(body)
        if how == 'error':
            return self.reply(500, {})
        if how == 'refused':
            return self.reply(404, {'code': 'AGENT_ALIAS_NOT_FOUND'})
        if how == 'lost':
            # Recorded, but the answer never reaches the hook.
            time.sleep(5)
            return None
        # Deliberately do not implement fallback_delivered or event-id dedupe here. The hook
        # must itself make an acknowledged fallback's replay record-only.
        forwarded = how == 'forward' and body['deliver']
        if forwarded:
            wakes.append(body['event_id'])
        reason = 'forwarded' if forwarded else ('shadow' if not body['deliver'] else 'no_route')
        return self.reply(202, {'event_id': body['event_id'], 'forwarded': forwarded, 'reason': reason})

    def log_message(self, *_args):
        pass


class Server(http.server.ThreadingHTTPServer):
    def handle_error(self, *_args):
        pass


with tempfile.TemporaryDirectory(prefix='grokbot-atoll-') as temp:
    root = Path(temp).resolve()
    hooks, home, work = root / 'hooks', root / 'home', root / 'work'
    for folder in (hooks, home, work):
        folder.mkdir()
    for name in ('registry-lib.sh', 'config-lib.sh', 'atoll-lib.sh', 'atoll-shadow-compare.sh'):
        (hooks / name).write_text((REPO / 'hooks' / name).read_text())
    server = Server(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f'http://127.0.0.1:{server.server_port}'
    (hooks / 'test.env').write_text(f'GROKBOT_WEBHOOK_URL={base}/callback\n')
    (hooks / 'atoll.key').write_text(KEY + '\n')
    env = dict(os.environ, HOME=str(home), GROKBOT_HOOKS_DIR=str(hooks), GROKBOT_STATE_DIR=str(root / 'state'),
               GROKBOT_T3_CLI='/nonexistent', GROKBOT_T3_DB_LOOKUP='0', GROKBOT_APPROVAL_MINUTES='0',
               NO_PROXY='127.0.0.1', no_proxy='127.0.0.1',
               GROKBOT_ATOLL_KEY_FILE=str(hooks / 'atoll.key'))
    for name in ('T3CODE_THREAD_ID', 'T3CODE_CLI_PATH', 'T3CODE_HOME'):
        env.pop(name, None)
    subprocess.run(['git', 'init', '-q', str(work)], check=True)
    log = hooks / 'notify.log'
    spool = hooks / 'atoll-spool'

    def config(**values):
        (hooks / 'config').write_text(''.join(f'{key}="{value}"\n' for key, value in values.items()))

    def flip(which):
        values = {'GROKBOT_ATOLL_URL': base, 'GROKBOT_ATOLL_ORG': 'org-1'}
        if which != 'off':
            values[f'GROKBOT_ATOLL_{which.upper()}_BOTS'] = 'other, test'
        config(**values)

    def completed():
        return log.read_text().count('worker-complete') if log.exists() else 0

    session_id = str(uuid.uuid4())

    def turn(status, status_name='.atoll-status', harness='claude', session=session_id, message='Last words'):
        (work / status_name).write_text(status)
        before = completed()
        payload = {'cwd': str(work), 'session_id': session, 'last_assistant_message': message}
        subprocess.run(['bash', str(REPO / 'hooks/notify.sh'), harness], input=json.dumps(payload),
                       text=True, env=env, cwd=root, check=True, capture_output=True)
        deadline = time.monotonic() + 30
        while completed() <= before:
            assert time.monotonic() < deadline, 'worker did not finish: ' + log.read_text()
            time.sleep(0.05)

    def spooled():
        return sorted(spool.glob('*.json')) if spool.exists() else []

    def reset():
        atoll_events.clear()
        direct.clear()

    (work / '.atoll').write_text(json.dumps({'agent': 'test', 'issue': 'AP-12'}))
    # The removed .grokbot names must be ignored next to the .atoll files.
    (work / '.grokbot').write_text('wrongbot\n')
    (work / '.grokbot-status').write_text('failed old name\n')

    # Off: direct only, unchanged body.
    flip('off')
    turn('done off https://github.com/o/r/pull/7')
    turn('waiting off')
    assert len(direct) == 1 and not atoll_events and 'atoll' not in direct[0], (direct, atoll_events)
    assert direct[0]['bot'] == 'test' and direct[0]['status'].startswith('done off'), direct[0]

    # Shadow: both, with the same id; Atoll gets no local path.
    reset()
    flip('shadow')
    turn('done shadow https://github.com/o/r/pull/7')
    assert len(direct) == 1 and len(atoll_events) == 1, (direct, atoll_events)
    event = atoll_events[0]
    assert event['deliver'] is False and direct[0]['atoll']['event_id'] == event['event_id']
    assert event['alias'] == 'test' and event['issue'] == 'AP-12' and event['harness'] == 'claude'
    assert event['thread']['id'] == session_id and event['pr_url'] == 'https://github.com/o/r/pull/7'
    assert event['kind'] == 'turn_ended' and event['excerpt'] == 'Last words' and event['occurred_at'].endswith('Z')
    assert not {'worktree', 'cwd', 'transcript_path'} & set(event) and str(work) not in json.dumps(event)
    assert not spooled()
    first_seq = event['seq']

    # Live success: nothing direct, and the status counts as sent.
    reset()
    flip('live')
    turn('done live')
    assert len(atoll_events) == 1 and not direct and atoll_events[0]['deliver'] is True, (direct, atoll_events)
    assert atoll_events[0]['seq'] > first_seq
    # A repeated or waiting status is not sent to the bot, but Atoll still records it.
    turn('done live')
    turn('waiting for review')
    assert not direct and [(e['status'], e['deliver']) for e in atoll_events[1:]] == [
        ('done live', False), ('waiting for review', False)], (direct, atoll_events)

    # needs_input atoll-ask does not wake the bot (deliver: False), unless notify is after the URL.
    reset()
    turn('needs_input atoll-ask https://atollhq.com/asks/1')
    turn('needs_input atoll-ask https://atollhq.com/asks/1 notify')
    assert not direct and [(e['status'], e['deliver']) for e in atoll_events] == [
        ('needs_input atoll-ask https://atollhq.com/asks/1', False),
        ('needs_input atoll-ask https://atollhq.com/asks/1 notify', True)], (direct, atoll_events)

    # No route: direct, spooled, and replayed in the same run with fallback_delivered.
    reset()
    mode['atoll'] = 'no_route'
    turn('needs_input no route')
    assert len(direct) == 1 and len(atoll_events) == 2, (direct, atoll_events)
    assert atoll_events[1]['event_id'] == atoll_events[0]['event_id'] == direct[0]['atoll']['event_id']
    assert atoll_events[1]['fallback_delivered'] is True and not spooled()
    assert atoll_events[1]['deliver'] is False

    # Atoll down: direct and spooled; it replays when Atoll is back.
    reset()
    mode['atoll'] = 'error'
    turn('needs_input atoll down')
    assert len(direct) == 1 and len(spooled()) == 1, (direct, spooled())
    down_id = direct[0]['atoll']['event_id']
    reset()
    mode['atoll'] = 'forward'
    turn('waiting for CI')
    assert not direct
    replayed = [e for e in atoll_events if e['event_id'] == down_id]
    assert len(replayed) == 1 and replayed[0]['fallback_delivered'] is True and not spooled(), atoll_events
    assert wakes.count(down_id) == 1, 'replay woke an acknowledged fallback twice'

    # Real --sweep drains the spool too, without a second wake. Secret-bearing status and
    # excerpts must not reach any spool file, including the temporary file before rename.
    reset()
    mode['atoll'] = 'error'
    placeholder = uuid.uuid4().hex
    env['REVIEW_TEST_ENV_VALUE'] = placeholder
    turn('done ' + placeholder, message=placeholder + ' ' + KEY)
    saved_id = direct[0]['atoll']['event_id']
    assert len(spooled()) == 1
    saved = json.loads(spooled()[0].read_text())
    assert saved['status'] == 'done' and saved['deliver'] is False
    assert saved['fallback_delivered'] is True
    assert not {'excerpt', 'branch', 'pr_url', 'issue'} & saved.keys()
    assert saved['thread'] == {'id': session_id}
    for file in spool.iterdir():
        data = file.read_text()
        assert placeholder not in data and KEY not in data, 'credential reached spool'
    mode['atoll'] = 'forward'
    subprocess.run(['bash', str(REPO / 'hooks/notify.sh'), '--sweep'], env=env, cwd=root,
                   check=True, capture_output=True)
    assert not spooled() and wakes.count(saved_id) == 1, 'sweep repeated direct wake'

    # Shadow and suppressed turn-end failures use the same safe spool writer.
    mode['atoll'] = 'error'
    flip('shadow')
    turn('done shadow ' + placeholder, message=placeholder)
    turn('waiting ' + placeholder, message=placeholder)
    assert len(spooled()) == 2
    for file in spool.iterdir():
        data = file.read_text()
        assert placeholder not in data and KEY not in data, 'record/shadow credential reached spool'
        assert json.loads(data)['deliver'] is False
    flip('live')
    mode['atoll'] = 'forward'
    turn('waiting cleanup')
    assert not spooled()

    # Both destinations down: preserve deliver:true so sweep can perform the first wake.
    reset()
    mode.update(atoll='error', direct=500)
    turn('done both down')
    undelivered_id = direct[0]['atoll']['event_id']
    saved = json.loads(spooled()[0].read_text())
    assert saved['deliver'] is True and saved['fallback_delivered'] is False
    mode.update(atoll='forward', direct=200)
    subprocess.run(['bash', str(REPO / 'hooks/notify.sh'), '--sweep'], env=env, cwd=root,
                   check=True, capture_output=True)
    assert not spooled() and wakes.count(undelivered_id) == 1

    # Approval posts bypass the worker lock. A concurrent sweep must not see their
    # event before the direct acknowledgement has set fallback_delivered.
    reset()
    mode.update(atoll='error', block_direct=True)
    payload = dict(cwd=str(work), session_id=session_id, notification_type='permission_prompt',
                   message='Permission needed')
    before = completed()
    subprocess.run(['bash', str(REPO / 'hooks/notify.sh'), 'claude-notify'],
                   input=json.dumps(payload), text=True, env=env, cwd=root,
                   check=True, capture_output=True)
    assert direct_entered.wait(15), 'approval did not reach direct post'
    assert not spooled(), 'event exposed to sweep before direct acknowledgement'
    try:
        subprocess.run(['bash', str(REPO / 'hooks/notify.sh'), '--sweep'], env=env, cwd=root,
                       check=True, capture_output=True)
        assert not spooled(), 'sweep found an in-flight direct event'
    finally:
        release_direct.set()
    deadline = time.monotonic() + 15
    while completed() < before + 2:
        assert time.monotonic() < deadline, 'approval did not finish'
        time.sleep(0.05)
    mode.update(atoll='forward', block_direct=False)
    approval_id = direct[0]['atoll']['event_id']
    assert json.loads(spooled()[0].read_text())['fallback_delivered'] is True
    subprocess.run(['bash', str(REPO / 'hooks/notify.sh'), '--sweep'], env=env, cwd=root,
                   check=True, capture_output=True)
    assert not spooled() and wakes.count(approval_id) == 1

    # Lost response: the 4 s timeout gives a direct copy with the same id.
    reset()
    mode['atoll'] = 'lost'
    turn('needs_input lost')
    assert len(direct) == 1 and atoll_events[0]['event_id'] == direct[0]['atoll']['event_id']
    assert len(spooled()) == 1
    lost_id = atoll_events[0]['event_id']
    reset()
    mode['atoll'] = 'forward'
    turn('done after the loss')
    assert [e['event_id'] for e in atoll_events if e['fallback_delivered']] == [lost_id] and not spooled()

    # Refused for good: direct, and nothing to replay.
    reset()
    mode['atoll'] = 'refused'
    turn('failed unknown alias')
    assert len(direct) == 1 and len(atoll_events) == 1 and not spooled()

    # No thread identity: direct only.
    reset()
    mode['atoll'] = 'forward'
    turn('failed no identity', session='')
    assert len(direct) == 1 and not atoll_events

    # The removed .grokbot names do not mark a worktree on their own: the marker map reports the
    # marker as gone, and .grokbot-status is not read.
    reset()
    (work / '.atoll').unlink()
    (work / '.atoll-status').unlink()
    (work / '.grokbot').write_text('test\n')
    turn('done old names', status_name='.grokbot-status')
    assert not direct and len(atoll_events) == 1, (direct, atoll_events)
    assert atoll_events[0]['route'] == 'map' and atoll_events[0]['status'].startswith('worktree_missing '), atoll_events[0]
    (work / '.grokbot').unlink()

    # A .atoll folder keeps its marker inside.
    reset()
    (work / '.atoll').mkdir()
    (work / '.atoll/marker.json').write_text(json.dumps({'agent': 'test', 'issue': 'AP-13'}))
    turn('done folder marker')
    assert atoll_events[0]['issue'] == 'AP-13'

    # .t3-callback names the bot and .t3-status wins; the issue still comes from the .atoll marker.
    reset()
    (work / '.t3-callback').write_text('test\n')
    (work / '.atoll/marker.json').write_text(json.dumps({'agent': 'wrongbot', 'issue': 'AP-14'}))
    (work / '.grokbot-status').write_text('failed old name\n')
    turn('done t3 names', status_name='.t3-status')
    assert atoll_events[0]['alias'] == 'test' and atoll_events[0]['issue'] == 'AP-14', atoll_events[0]
    assert atoll_events[0]['status'] == 'done t3 names', atoll_events[0]

    # The comparison script reads the log and the report.
    seen = [e['event_id'] for e in atoll_events]
    shadow_id = next(line.split('event_id=')[1].split()[0] for line in log.read_text().splitlines() if 'mode=shadow' in line)
    report.update({'truncated': False, 'events': [
        {'event_id': shadow_id, 'status_word': 'done', 'would_forward': 'duplicate_status', 'latency_ms': 120},
        {'event_id': 'extra-1', 'status_word': 'failed', 'would_forward': 'forward', 'latency_ms': 300},
    ]})
    compared = subprocess.run(['bash', str(hooks / 'atoll-shadow-compare.sh'), 'test', '2000-01-01T00:00:00Z'],
                              env=env, capture_output=True, text=True, check=True).stdout
    assert 'direct pings Atoll would not forward: 1' in compared, compared
    assert 'Atoll would forward, no direct ping: 1' in compared and 'p95 hook to Atoll ms: 300' in compared, compared

    assert KEY not in log.read_text(), 'the key reached the log'
    assert not list(hooks.glob('.atoll-*')), 'temporary files left behind'
    server.shutdown()
print('atoll-test: ok')
