#!/usr/bin/env python3
"""Turn runtime reporter (docs/turn-runtime.md) against a fixture T3 database and a fake Atoll on loopback.

The fake Atoll keeps runs, thread links and events, has the real rules for when an event is stale and when a
turn event makes a new run, and serves its event report; every test fails when it accepts such an event.

The poll and the sender are driven step by step with an injected clock; a few tests at the end run the
real program and the control script (with a fake systemctl and a temporary HOME). Nothing here reads
real paths or leaves loopback.
"""
import http.server
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import uuid

REPO = Path(__file__).resolve().parents[1]
PROGRAM = REPO / 'turn-runtime' / 'turn_runtime.py'
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location('turn_runtime', PROGRAM)
tr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tr)

P = 'orchestration_v2_projection_'
ORG = 'aeaa01a9-7251-4fa6-b7c3-e525175d0cfb'
VMG_ORG = '0538a1dc-bba0-4d61-9afd-cf2e39031c2d'
PRIVATE = ['SECRET-TITLE', 'SECRET-BRIEF', 'secret-branch', 'SECRET-NOTE', 'SECRET-PROMPT', 'sk_test_']
OPUS, SONNET = 'claude-opus-5-6', 'claude-sonnet-5-6'
START_KEYS = {'event_id', 'kind', 'alias', 'harness', 'thread', 'occurred_at', 'seq', 'deliver', 'runtime'}

T3_SCHEMA = f'''
CREATE TABLE {P}runs (
  run_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, ordinal INTEGER NOT NULL, provider TEXT NOT NULL,
  provider_thread_id TEXT, status TEXT NOT NULL, requested_at TEXT NOT NULL, completed_at TEXT,
  payload_json TEXT NOT NULL, provider_instance_id TEXT, model_anchor INTEGER NOT NULL DEFAULT 0);
CREATE INDEX {P}runs_recovery_idx ON {P}runs(status, thread_id)
  WHERE status IN ('queued', 'preparing', 'starting', 'running', 'waiting');
CREATE TABLE {P}provider_turns (
  provider_turn_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, provider_thread_id TEXT NOT NULL,
  node_id TEXT NOT NULL, run_attempt_id TEXT, ordinal INTEGER NOT NULL, status TEXT NOT NULL,
  started_at TEXT, completed_at TEXT, payload_json TEXT NOT NULL);
CREATE INDEX {P}provider_turns_attempt_idx ON {P}provider_turns(run_attempt_id);
CREATE TABLE {P}provider_sessions (
  provider_session_id TEXT PRIMARY KEY, thread_id TEXT, provider TEXT NOT NULL, status TEXT NOT NULL,
  model TEXT, updated_at TEXT NOT NULL, payload_json TEXT NOT NULL, driver TEXT, provider_instance_id TEXT);
CREATE INDEX {P}provider_sessions_instance_status_idx ON {P}provider_sessions(provider_instance_id, status);
CREATE TABLE {P}threads (
  thread_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, title TEXT NOT NULL, default_provider TEXT NOT NULL,
  runtime_mode TEXT NOT NULL, interaction_mode TEXT NOT NULL, active_provider_thread_id TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, archived_at TEXT, deleted_at TEXT,
  payload_json TEXT NOT NULL, provider_instance_id TEXT, fork_run_ids_json TEXT);
CREATE TABLE {P}subagents (
  subagent_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT, parent_node_id TEXT NOT NULL,
  provider TEXT NOT NULL, provider_thread_id TEXT, child_thread_id TEXT, origin TEXT NOT NULL,
  status TEXT NOT NULL, started_at TEXT, completed_at TEXT, updated_at TEXT NOT NULL,
  payload_json TEXT NOT NULL, driver TEXT, provider_instance_id TEXT, completion_delivery_state TEXT);
CREATE INDEX {P}subagents_thread_idx ON {P}subagents(thread_id, started_at, subagent_id);
CREATE TABLE {P}turn_items (
  turn_item_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT, node_id TEXT, provider_thread_id TEXT,
  provider_turn_id TEXT, parent_item_id TEXT, ordinal INTEGER NOT NULL, type TEXT NOT NULL,
  status TEXT NOT NULL, updated_at TEXT NOT NULL, payload_json TEXT NOT NULL,
  inline_work_output INTEGER NOT NULL DEFAULT 0);
CREATE INDEX {P}turn_items_user_message_idx ON {P}turn_items(thread_id, ordinal, turn_item_id)
  WHERE type = 'user_message';
CREATE TABLE projection_projects (
  project_id TEXT PRIMARY KEY, title TEXT NOT NULL, workspace_root TEXT NOT NULL, scripts_json TEXT NOT NULL,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT);
'''


class Handler(http.server.BaseHTTPRequestHandler):
    def key(self):
        return self.headers['Authorization'].removeprefix('Bearer ')

    def reply(self, answered):
        if answered is None:                  # hang up without an answer
            self.close_connection = True
            return
        status, headers, payload = answered
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.requests.append({'path': self.path, 'key': self.key(), 'body': body})
        answered = self.server.respond(self.key(), body)
        if answered and answered[0] < 300:
            self.server.record(body)
        self.reply(answered)

    def do_GET(self):
        self.server.gets.append({'key': self.key(), 'path': self.path})
        answered = self.server.override(self.key(), self.path)
        self.reply(self.server.read(self.key(), self.path) if answered == 'default' else answered)

    def log_message(self, *_args):
        pass


class Atoll(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(('127.0.0.1', 0), Handler)
        self.requests, self.gets, self.created = [], [], []
        self.runs, self.links, self.report, self.recorded = [], {}, [], set()
        self.skew = 0                        # seconds that Atoll's clock is ahead of this machine's
        self.threads = {}                    # what the thread row keeps of its last event that was not stale
        self.clock = time.time
        self.respond = self.accept
        self.override = lambda _key, _path: 'default'
        threading.Thread(target=self.serve_forever, args=(0.05,), daemon=True).start()

    def register(self, thread, *owners, routing=True, external=True, linked=True):
        """A run for a thread. external=False: it holds the thread by its routing only."""
        run = {'id': str(uuid.uuid4()), 'owners': owners or ('grokky',), 'state': 'running',
               'routing': {'harness': 't3', 'thread_id': thread} if routing else None,
               'harness_kind': 't3' if external else None, 'external_run_id': thread if external else None,
               'issue_id': str(uuid.uuid4()), 'by_event': False}
        self.runs.append(run)
        if linked:
            self.links[thread] = run['issue_id']
        return run

    def store_event(self, thread, event_id, at, seq, word, kind):
        """record_agent_event: an event is stale only when neither its seq nor its time is newer. Every
        event is stored; only one that is not stale moves the thread."""
        row = {'event_id': event_id, 'thread_id': thread, 'kind': kind, 'status_word': word, 'occurred_at': at,
               'received_at': tr.iso(int((self.clock() + self.skew) * 1000)), 'transition': None, 'seq': seq}
        self.report.append(row)
        last = self.threads.get(thread)
        if last and seq <= last['seq'] and at <= last['occurred_at']:
            # Equal in both: the thread does not move, but the transition compares only these two and applies.
            row['transition'] = None if (seq, at) == (last['seq'], last['occurred_at']) else 'stale'
        else:
            self.threads[thread] = {'seq': seq, 'occurred_at': at, 'word': word}
        return row

    def other_event(self, thread, word='done', at=None, seq=None, kind='turn_ended', applied=True):
        """An event of another sender (a hook). By default now: after all that the thread has. at (ms)
        and seq (us) let it be older in time and yet later in number, as a slow hook can be."""
        last = self.threads.get(thread)
        if at is None:
            at = max(int(self.clock() * 1000), last['seq'] // 1000 + 1 if last else 0)
        row = self.store_event(thread, str(uuid.uuid4()), tr.iso(at), at * 1000 if seq is None else seq, word, kind)
        if applied and row['transition'] is None:
            done = {'done': 'applied_succeeded', 'failed': 'applied_failed'}.get(word, 'applied_waiting')
            row['transition'] = 'flag_only' if kind == 'approval' else done
        return row

    def newest(self, thread):
        """By time, as the thread list shows it: not always the event that was applied last."""
        return max((r for r in self.report if r['thread_id'] == thread),
                   key=lambda r: (r['occurred_at'], r['seq']), default=None)

    def close_run(self, run, state='succeeded', by_event=False):
        """Closed by the agent, or by another sender's event (`done`, `failed`)."""
        run.update(state=state, by_event=by_event)
        if by_event:
            self.other_event(run['routing']['thread_id'] if run['routing'] else run['external_run_id'],
                             'failed' if state == 'failed' else 'done')

    @staticmethod
    def active(run):
        return run['state'] not in tr.CLOSED_STATES

    def record(self, body):
        """What the database does with a turn event: apply_agent_event_transition, then
        find_or_create_execution_for_thread. self.created holds each event that made a new run."""
        thread = body['thread']['id']
        if body['event_id'] in self.recorded:
            return                               # a repeat moves nothing
        self.recorded.add(body['event_id'])
        word = 'running' if body['kind'] == 'turn_started' else body['status'].split()[0]
        row = self.store_event(thread, body['event_id'], body['occurred_at'], body['seq'], word, body['kind'])
        if thread not in self.links:
            row['transition'] = 'unlinked'
        last = self.threads[thread]
        if row['transition'] or (last['seq'], last['occurred_at']) != (body['seq'], body['occurred_at']):
            return                               # unlinked, or not the thread's current event: no transition
        row['transition'] = 'applied_running' if word == 'running' else 'applied_waiting'
        bound = [r for r in self.runs if r['routing'] and r['routing']['thread_id'] == thread]
        if any(map(self.active, bound)):
            return                               # the run that holds the thread moves
        own = [r for r in self.runs if r['harness_kind'] == 't3' and r['external_run_id'] == thread]
        known = [r for r in self.runs if r in bound or r in own]
        previous = known[-1] if known else None  # the newest by creation
        reopened = previous and previous['state'] in ('succeeded', 'failed') and previous['by_event']
        if not previous or reopened or not own:
            self.created.append(body)
        else:
            row['transition'] = 'execution_thread_closed'      # the thread's own row, closed: refused

    @staticmethod
    def accept(_key, body):
        return 202, {}, {'event_id': body['event_id'], 'forwarded': False, 'reason': 'shadow'}

    def read(self, key, path):
        url = urllib.parse.urlsplit(path)
        query = dict(urllib.parse.parse_qsl(url.query))
        prefix = f'/api/orgs/{ORG}/'
        name = url.path.removeprefix(prefix)
        profile = key.removeprefix('sk_test_')
        if name == 'executions':
            if set(query) != {'active', 'limit', 'offset'} or (query['active'], query['limit']) != ('true', '100'):
                return 400, {}, {'error': 'Invalid agent execution request'}
            mine = [r for r in self.runs if profile in r['owners'] and self.active(r)]
            page = mine[int(query['offset']):][:100]
            fields = ('id', 'state', 'routing', 'harness_kind', 'external_run_id')
            items = [{f: r[f] for f in fields} for r in page]
            return 200, {}, {'executions': items, 'total': len(mine), 'limit': 100}
        if name.startswith('executions/'):
            for run in self.runs:
                if run['id'] == name.split('/')[1] and profile in run['owners']:
                    fields = ('id', 'state', 'harness_kind', 'external_run_id', 'issue_id')
                    return 200, {}, {'execution': {f: run[f] for f in fields}}
            return 404, {}, {}
        if name == 'agent-events/report' and set(query) == {'since', 'limit'}:
            since, limit = tr.parse_ms(query['since']), int(query['limit'])
            rows = [{k: v for k, v in r.items() if k != 'seq'} for r in self.report
                    if tr.parse_ms(r['received_at']) >= since]
            return 200, {}, {'since': query['since'], 'truncated': len(rows) > limit, 'events': rows[:limit]}
        if name == 'agent-threads' and set(query) == {'thread_id', 'limit'}:
            thread = query['thread_id']
            known = thread in self.links or thread in self.threads
            rows = [{'thread_id': thread, 'issue_id': self.links.get(thread)}] if known else []
            return 200, {}, {'threads': rows}
        return 404, {}, {}

    def handle_error(self, *_args):
        pass


def answer(status, payload=None, headers=None):
    return lambda *_args: (status, headers or {}, {} if payload is None else payload)


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class World(unittest.TestCase):
    """One temporary machine: T3 database, worktrees, Atoll config, service state and a fake Atoll."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='turn-runtime-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.state = self.root / 'state'
        self.state.mkdir()
        self.clock = Clock(1_798_800_000.0)
        self.atoll = Atoll()
        self.atoll.clock = self.clock
        self.addCleanup(self.atoll.server_close)
        self.addCleanup(self.atoll.shutdown)
        self.t3 = sqlite3.connect(self.root / 't3.sqlite', isolation_level=None, check_same_thread=False)
        self.addCleanup(self.t3.close)
        self.t3.executescript('PRAGMA synchronous=OFF;' + T3_SCHEMA)
        self.paths = tr.Paths({'HOME': str(self.root), 'GROKBOT_TURN_DIR': str(self.state),
                               'GROKBOT_T3_DB': str(self.root / 't3.sqlite'),
                               'GROKBOT_REGISTRY_DB': str(self.root / 'threads.sqlite'),
                               'GROKBOT_ATOLL_CONFIG': str(self.root / 'atoll.json')})
        self.base = f'http://127.0.0.1:{self.atoll.server_port}'
        names = ['grokky', 'coily', 'tidey', 'tidey-code', 'ranky-main', 'vmg-bot']
        self.profiles = {name: {'apiKey': f'sk_test_{name}', 'orgId': VMG_ORG if name == 'vmg-bot' else ORG,
                                'baseUrl': self.base} for name in names}
        self.write_atoll()
        self.settings = json.loads((REPO / 'turn-runtime' / 'config.example.json').read_text())
        self.configure(mode='live', only_bots='*')
        self.apps = []
        self.addCleanup(lambda: [app.close() for app in self.apps])

    def tearDown(self):
        self.assertEqual(self.atoll.created, [], 'an event would have created a run')
        sent, last = set(), {}
        for body in (request['body'] for request in self.atoll.requests):
            if body['event_id'] in sent:
                continue
            sent.add(body['event_id'])
            thread, order = body['thread']['id'], (body['seq'], body['occurred_at'])
            self.assertEqual(order[1], tr.iso(order[0] // 1000), 'seq and time are one number')
            if thread in last:
                self.assertTrue(order[0] > last[thread][0] and order[1] > last[thread][1], (last[thread], order))
            last[thread] = order

    # -- the machine ------------------------------------------------------------------------------

    def write_atoll(self):
        (self.root / 'atoll.json').write_text(json.dumps({'profiles': self.profiles}))

    def configure(self, **changes):
        self.settings.update(changes)
        target = self.state / 'config.json'
        target.with_suffix('.new').write_text(json.dumps(self.settings))
        target.with_suffix('.new').replace(target)

    def app(self):
        app = tr.App(self.paths, clock=self.clock, timeout=2)
        self.apps.append(app)
        app.tracker.poll()
        app.sender.config.load()
        return app

    def restart(self, app):
        app.close()
        self.apps.remove(app)
        return self.app()

    def step(self, app, advance=0):
        """One poll and everything the sender may send. Returns the request bodies made by this step."""
        self.clock.now += advance
        before = len(self.atoll.requests)
        app.tracker.poll()
        app.sender.drain()
        return [r['body'] for r in self.atoll.requests[before:]]

    def now(self, offset=0):
        return tr.iso(int((self.clock.now + offset) * 1000))

    def worktree(self, name, bot=None):
        folder = self.root / 'worktrees' / name
        folder.mkdir(parents=True, exist_ok=True)
        if bot:
            (folder / '.t3-callback').write_text(bot + '\n')
        return folder

    def status_file(self, folder, text, offset=0, name='.t3-status'):
        path = folder / name
        path.write_bytes(text if isinstance(text, bytes) else text.encode())
        os.utime(path, (self.clock.now + offset, self.clock.now + offset))

    # -- T3 ---------------------------------------------------------------------------------------

    def thread(self, thread_id, worktree=None, parent=None, relation=None, project='p1'):
        payload = {'title': 'SECRET-TITLE', 'branch': 'secret-branch', 'worktreePath': worktree and str(worktree),
                   'lineage': {'parentThreadId': parent, 'relationshipToParent': relation}}
        self.t3.execute(f"INSERT INTO {P}threads(thread_id, project_id, title, default_provider, runtime_mode, "
                        f"interaction_mode, created_at, updated_at, payload_json) "
                        f"VALUES (?, ?, 'SECRET-TITLE', 'x', 'x', 'x', ?, ?, ?)",
                        (thread_id, project, self.now(), self.now(), json.dumps(payload)))

    def marked(self, thread_id='T1', bot='grokky', run=True, **kwargs):
        """A thread with its own worktree and marker and, normally, a run in Atoll."""
        folder = self.worktree(thread_id, bot)
        self.thread(thread_id, folder, **kwargs)
        if run:
            self.atoll.register(thread_id, {'ranky': 'ranky-main'}.get(bot, bot))
        return folder

    def run_(self, run_id, thread_id='T1', status='running', model=OPUS, executed='=', driver='claudeAgent',
             instance='claude_proxy', started='now', offset=0):
        """A run as T3 records it, with its provider turn unless executed is None."""
        started = self.now(offset) if started == 'now' else started
        done = self.now(offset) if status in tr.TERMINAL else None
        payload = {'startedAt': started, 'completedAt': done, 'activeAttemptId': f'{run_id}:a1',
                   'modelSelection': {'instanceId': instance, 'model': model}, 'prompt': 'SECRET-PROMPT'}
        ordinal = self.t3.execute(f'SELECT count(*) FROM {P}runs').fetchone()[0]
        self.t3.execute(f"INSERT INTO {P}runs(run_id, thread_id, ordinal, provider, status, requested_at, "
                        f"completed_at, payload_json, provider_instance_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (run_id, thread_id, ordinal, instance, status, self.now(offset), done,
                         json.dumps(payload), instance))
        if executed:
            self.provider_turn(f'{run_id}:a1', model if executed == '=' else executed, driver)

    def provider_turn(self, attempt, model, driver='claudeAgent'):
        payload = {'model': model, 'nativeTurnRef': {'driver': driver}}
        self.t3.execute(f"INSERT OR REPLACE INTO {P}provider_turns VALUES (?, 't', 'pt', 'n', ?, 1, 'running', "
                        f"NULL, NULL, ?)", (f'{attempt}:turn', attempt, json.dumps(payload)))

    def update_run(self, run_id, status=None, **payload):
        row = self.t3.execute(f'SELECT status, completed_at, payload_json FROM {P}runs WHERE run_id = ?',
                              (run_id,)).fetchone()
        status = status or row[0]
        data = dict(json.loads(row[2]), **payload)
        done = row[1]
        if status in tr.TERMINAL and not done:
            done = data['completedAt'] = self.now()
        self.t3.execute(f'UPDATE {P}runs SET status = ?, completed_at = ?, payload_json = ? WHERE run_id = ?',
                        (status, done, json.dumps(data), run_id))

    def subagent(self, subagent_id, parent, child, status='running', origin='provider_native', model=SONNET):
        self.t3.execute(f"INSERT INTO {P}subagents(subagent_id, thread_id, parent_node_id, provider, child_thread_id, "
                        f"origin, status, started_at, updated_at, payload_json, driver) "
                        f"VALUES (?, ?, 'n', 'x', ?, ?, ?, ?, ?, ?, ?)",
                        (subagent_id, parent, child, origin, status, self.now(), self.now(),
                         json.dumps({'model': model, 'prompt': 'SECRET-PROMPT'}),
                         'claudeAgent' if child else 'remote'))

    def registry(self, rows):
        db = sqlite3.connect(self.paths.registry)
        db.execute('CREATE TABLE IF NOT EXISTS threads (thread_id TEXT, bot TEXT, updated_at TEXT)')
        db.executemany("INSERT INTO threads VALUES (?, ?, '2027')", rows)
        db.commit()
        db.close()

    def outbox(self, app):
        return app.store.all('SELECT * FROM outbox ORDER BY id')

    def log(self):
        path = self.state / 'turn-runtime.log'
        return path.read_text() if path.exists() else ''


class Turns(World):
    def test_start_and_end_with_exactly_these_fields(self):
        folder = self.marked()
        app = self.app()
        started = self.now()
        self.run_('R1')
        [start] = self.step(app)
        self.assertEqual(set(start), START_KEYS)
        self.assertEqual(start['thread'], {'id': 'T1'})
        self.assertEqual((start['kind'], start['alias'], start['harness'], start['deliver']),
                         ('turn_started', 'grokky', 't3', False))
        self.assertEqual(start['occurred_at'], started)
        self.assertEqual(start['seq'], int(self.clock.now * 1000) * 1000)
        self.assertEqual(start['runtime'], {'tool': 'claude-code', 'model': OPUS,
                                            'turn_id': str(uuid.uuid5(tr.NAMESPACE, 'R1'))})
        uuid.UUID(start['event_id'])
        self.assertEqual(self.atoll.requests[0]['path'], f'/api/orgs/{ORG}/agent-events')
        self.assertEqual(self.atoll.requests[0]['key'], 'sk_test_grokky')
        self.assertEqual(self.step(app, 1), [])
        self.status_file(folder, 'milestone SECRET-NOTE', 9)
        self.clock.now += 10
        self.update_run('R1', 'completed')
        [end] = self.step(app)
        self.assertEqual(set(end), START_KEYS | {'status'})
        self.assertEqual((end['kind'], end['status']), ('turn_ended', 'milestone'))
        self.assertEqual(end['runtime'], start['runtime'])
        self.assertEqual(end['occurred_at'], self.now())
        self.assertGreater(end['seq'], start['seq'])
        self.assertNotEqual(end['event_id'], start['event_id'])
        self.assertEqual(self.step(app, 5), [])

    def test_mid_turn_model_change(self):
        self.marked()
        app = self.app()
        self.run_('R1')
        [start] = self.step(app)
        self.provider_turn('R1:a1', SONNET)
        [change] = self.step(app, 7)
        self.assertEqual((change['kind'], change['runtime']['model']), ('turn_started', SONNET))
        self.assertEqual(change['runtime']['turn_id'], start['runtime']['turn_id'])
        self.assertNotEqual(change['event_id'], start['event_id'])
        self.assertGreater(change['seq'], start['seq'])
        self.assertEqual(change['occurred_at'], self.now())
        self.provider_turn('R1:a1', OPUS)
        self.update_run('R1', 'completed')        # seen only together with the end: stays before it
        change, end = self.step(app, 3)
        self.assertEqual((change['kind'], change['runtime']['model'], end['kind']),
                         ('turn_started', OPUS, 'turn_ended'))
        self.assertLess(change['occurred_at'], end['occurred_at'])
        self.assertLess(change['seq'], end['seq'])

    def test_auto_and_then_the_model_it_chose(self):
        self.marked()
        app = self.app()
        self.run_('R1', model='auto', executed=None, driver='cursor', instance='cursor')
        self.session('cursor', 'cursor')
        [start] = self.step(app)
        self.assertEqual((start['runtime']['tool'], start['runtime']['model']), ('cursor', 'auto'))
        self.provider_turn('R1:a1', 'auto', 'cursor')
        self.assertEqual(self.step(app, 1), [])
        self.provider_turn('R1:a1', 'gpt-6.1-sol', 'cursor')
        [change] = self.step(app, 1)
        self.assertEqual(change['runtime']['model'], 'gpt-6.1-sol')

    def session(self, instance, driver):
        self.t3.execute(f"INSERT INTO {P}provider_sessions VALUES (?, NULL, 'x', 'ready', NULL, ?, '{{}}', ?, ?)",
                        (f's-{instance}', self.now(), driver, instance))

    def test_antigravity_thinking_level_is_not_a_model_change(self):
        self.marked()
        app = self.app()
        self.session('antigravity', 'antigravity')
        self.run_('R1', model='gemini-helium', executed=None, instance='antigravity')
        [start] = self.step(app)
        self.provider_turn('R1:a1', 'gemini-helium-high', 'antigravity')
        self.assertEqual(self.step(app, 1), [])
        self.assertEqual((start['runtime']['tool'], start['runtime']['model']), ('antigravity', 'gemini-helium'))

    def test_steering_restart_is_the_same_turn(self):
        self.marked()
        app = self.app()
        self.run_('R1', executed=SONNET)
        [start] = self.step(app)
        self.update_run('R1', activeAttemptId='R1:a2')
        self.assertEqual(self.step(app, 1), [], 'no provider turn yet: not a change back to the selection')
        self.provider_turn('R1:a2', SONNET)
        self.assertEqual(self.step(app, 1), [])
        self.provider_turn('R1:a2', OPUS)
        [change] = self.step(app, 1)
        self.assertEqual(change['runtime']['turn_id'], start['runtime']['turn_id'])

    def test_tool_names_and_atoll_limits(self):
        app = self.app()
        cases = [('githubCopilot', OPUS, {'tool': 'github-copilot', 'model': OPUS}),
                 ('grok', OPUS, {'tool': 'grok', 'model': OPUS}),
                 ('t3', OPUS, {'model': OPUS}),
                 ('x' * 65, 'm' * 129, None)]
        for number, (driver, model, expected) in enumerate(cases):
            self.marked(f'T{number}')
            self.run_(f'R{number}', f'T{number}', model=model, driver=driver, instance=f'i{number}')
            [start] = self.step(app, 16)
            runtime = start.get('runtime')
            self.assertEqual(runtime and {k: v for k, v in runtime.items() if k != 'turn_id'}, expected)

    def test_unknown_driver_starts_without_runtime_and_sends_it_later(self):
        self.marked()
        app = self.app()
        self.run_('R1', executed=None)
        self.assertEqual(self.step(app), [])
        self.assertEqual(self.step(app, 2), [])
        [start] = self.step(app, 2)
        self.assertNotIn('runtime', start)
        self.provider_turn('R1:a1', OPUS)
        [change] = self.step(app, 1)
        self.assertEqual((change['kind'], change['runtime']['tool']), ('turn_started', 'claude-code'))

    def test_app_owned_sub_agent_has_a_parent_and_never_reads_the_shared_status(self):
        folder = self.marked()
        self.thread('C1', folder, parent='T1', relation='subagent')
        app = self.app()
        self.run_('R1', 'C1')
        [start] = self.step(app)
        self.assertEqual(start['thread'], {'id': 'C1', 'parent_id': 'T1'})
        self.assertEqual(set(start), START_KEYS, 'no issue and nothing else')
        self.status_file(folder, 'milestone', 1)
        self.clock.now += 2
        self.update_run('R1', 'completed')
        [end] = self.step(app)
        self.assertEqual((end['status'], end['thread']), ('idle', start['thread']))

    def test_provider_native_sub_agent(self):
        folder = self.marked()
        app = self.app()
        self.run_('R1')
        self.step(app)
        self.thread('C1', folder, parent='T1', relation='subagent')
        self.thread('C2', folder, parent='T1', relation='subagent')
        self.clock.now += 1
        self.subagent('S1', 'T1', 'C1')
        self.subagent('S2', 'T1', None)      # runs on another machine: not reported
        [start] = self.step(app)
        self.assertEqual(start['thread'], {'id': 'C1', 'parent_id': 'T1'})
        self.assertEqual((start['runtime']['tool'], start['runtime']['model']), ('claude-code', SONNET))
        self.status_file(folder, 'milestone', 1)
        self.clock.now += 2
        self.t3.execute(f"UPDATE {P}subagents SET status = 'completed', completed_at = ? WHERE subagent_id = 'S1'",
                        (self.now(),))
        [end] = self.step(app)
        self.assertEqual((end['kind'], end['status'], end['thread']['id']), ('turn_ended', 'idle', 'C1'))
        self.assertEqual(self.step(app, 1), [])

    def test_a_turn_that_ended_before_it_was_seen_sends_nothing(self):
        self.marked()
        app = self.app()
        self.run_('R1', status='completed')
        self.assertEqual(self.step(app), [])
        self.assertEqual(self.atoll.gets, [])

    def test_two_turns_seen_in_one_pass_are_reported_in_order(self):
        self.marked()
        app = self.app()
        self.run_('R1')
        self.step(app)
        self.clock.now += 5
        self.update_run('R1', 'completed')
        self.run_('R2')
        end, start = self.step(app)
        self.assertEqual((end['kind'], start['kind']), ('turn_ended', 'turn_started'))
        self.assertLess(end['seq'], start['seq'])

    def test_terminal_states_are_idle(self):
        folder = self.marked()
        app = self.app()
        for number, how in enumerate(['interrupted', 'failed', 'cancelled', 'rolled_back', 'deleted']):
            self.run_(f'R{number}')
            self.step(app, 61)
            self.status_file(folder, 'milestone', 1)
            self.clock.now += 2
            if how == 'deleted':
                self.t3.execute(f'DELETE FROM {P}runs WHERE run_id = ?', (f'R{number}',))
            else:
                self.update_run(f'R{number}', how)
            [end] = self.step(app)
            self.assertEqual((how, end['kind'], end['status']), (how, 'turn_ended', 'idle'))

    def test_run_that_never_executed_is_not_reported(self):
        self.marked()
        app = self.app()
        self.run_('R1', status='queued', started=None, executed=None)
        self.assertEqual(self.step(app), [])
        self.update_run('R1', 'cancelled')
        self.assertEqual(self.step(app, 1), [])
        self.assertEqual(app.store.one("SELECT phase FROM turns")['phase'], 'done')


class Statuses(World):
    SAFE = {'waiting', 'milestone', 'idle'}

    def end_with(self, app, folder, number, text, offset=1, name='.t3-status'):
        self.run_(f'R{number}')
        self.step(app, 61)
        for old in ('.t3-status', '.atoll-status'):
            (folder / old).unlink(missing_ok=True)
        if text is not None:
            self.status_file(folder, text, offset, name)
        self.clock.now += 2
        self.update_run(f'R{number}', 'completed')
        [end] = self.step(app)
        return end['status']

    def test_every_word_and_hostile_files_give_only_the_three_safe_words(self):
        folder = self.marked()
        app = self.app()
        cases = [('milestone', 'milestone'), ('idle', 'idle'), ('waiting', 'waiting'), ('done', 'waiting'),
                 ('failed', 'waiting'), ('needs_input', 'waiting'), ('needs_input atoll-ask https://x/1', 'waiting'),
                 ('done SECRET-NOTE', 'waiting'), ('milestone\nfailed', 'milestone'), ('idle done failed', 'idle'),
                 ('DONE', 'idle'), ('done;', 'idle'), ('done\x00', 'idle'), ('', 'idle'), ('   \n', 'idle'),
                 ('blocked SECRET-NOTE', 'idle'), (b'\xff\xfe done', 'idle'), (' ' * 70 + 'milestone', 'idle'),
                 ('x' * 5000, 'idle')]
        for number, (text, expected) in enumerate(cases):
            got = self.end_with(app, folder, number, text)
            self.assertEqual((text, got), (text, expected))
            self.assertIn(got, self.SAFE)
        self.assertNotIn('SECRET-NOTE', json.dumps([r['body'] for r in self.atoll.requests]))

    def test_only_a_file_written_during_the_run_counts(self):
        folder = self.marked()
        app = self.app()
        self.assertEqual(self.end_with(app, folder, 1, 'milestone', offset=-3600), 'idle')
        self.assertEqual(self.end_with(app, folder, 2, 'milestone', offset=60), 'idle')
        self.assertEqual(self.end_with(app, folder, 3, 'milestone', offset=1, name='.atoll-status'), 'milestone')
        self.assertEqual(self.end_with(app, folder, 4, None), 'idle')

    def test_no_own_worktree_is_idle(self):
        root = self.worktree('root', 'grokky')
        self.t3.execute("INSERT INTO projection_projects VALUES ('p1', 'x', ?, '[]', 'x', 'x', NULL)", (str(root),))
        self.thread('T1')
        self.atoll.register('T1', 'grokky')
        app = self.app()
        self.run_('R1')
        self.step(app)
        self.status_file(root, 'milestone', 1)
        self.clock.now += 2
        self.update_run('R1', 'completed')
        self.assertEqual(self.step(app)[0]['status'], 'idle')

    def test_the_body_builder_refuses_any_other_status(self):
        data = {'kind': 'turn_ended', 'thread_id': 'T1', 'parent_id': None, 'at': 0, 'tool': None, 'model': None,
                'turn_id': 'x'}
        for status in ('done', 'done Reported done.', 'failed', 'needs_input', 'milestone now', 'running', '', None):
            self.assertEqual(tr.build_body('e', dict(data, status=status), 'a', True)['status'], 'idle')
        for status in sorted(self.SAFE):
            self.assertEqual(tr.build_body('e', dict(data, status=status), 'a', True)['status'], status)
        started = dict(data, kind='turn_started', status='done')
        self.assertNotIn('status', tr.build_body('e', started, 'a', True))


class Bots(World):
    def test_late_marker_keeps_the_real_start_time(self):
        folder = self.worktree('T1')
        self.thread('T1', folder)
        self.atoll.register('T1')
        app = self.app()
        started = self.now()
        self.run_('R1')
        self.assertEqual(self.step(app), [])
        (folder / '.t3-callback').write_text('grokky\n')
        [start] = self.step(app, 20)
        self.assertEqual(start['occurred_at'], started)

    def test_marker_after_two_minutes(self):
        folder = self.worktree('T1')
        self.thread('T1', folder)
        self.atoll.register('T1')
        app = self.app()
        self.run_('R1')
        self.step(app)
        self.step(app, 121)
        (folder / '.atoll').write_text('{"agent": "grokky", "issue": "BOA-1"}')
        self.assertEqual(self.step(app, 5), [], 'after 2 minutes it looks every 30 s')
        self.assertEqual(len(self.step(app, 26)), 1)

    def test_no_bot_sends_nothing(self):
        self.thread('T1', self.worktree('T1'))
        app = self.app()
        self.run_('R1')
        self.step(app)
        self.update_run('R1', 'completed')
        self.assertEqual(self.step(app, 1), [])
        self.assertEqual(app.store.one('SELECT phase FROM turns')['phase'], 'done')

    def test_registry_parent_chain_project_and_cycles(self):
        folder = self.worktree('parent', 'coily')
        self.registry([('T-reg', 'grokky'), ('P-reg', 'grokky')])
        self.thread('T-reg')
        self.thread('P-mark', folder)
        self.thread('C-mark', parent='P-mark', relation='subagent')
        self.thread('P-reg')
        self.thread('C-reg', parent='P-reg')
        self.thread('A', parent='B')
        self.thread('B', parent='A')
        root = self.worktree('root', 'coily')
        self.t3.execute("INSERT INTO projection_projects VALUES ('p2', 'x', ?, '[]', 'x', 'x', NULL)", (str(root),))
        self.thread('T-project', project='p2')
        app = self.app()
        expected = {'T-reg': 'grokky', 'C-mark': 'coily', 'C-reg': 'grokky', 'T-project': 'coily', 'A': ''}
        self.assertEqual({t: app.tracker.bot_of(t) for t in expected}, expected)

    def test_vmg_is_skipped_twice(self):
        self.marked('T1', 'orcy', run=False)             # not in `bots`
        self.marked('T2', 'vmgbot', run=False)           # listed, but its org is not allowed
        self.settings['bots']['vmgbot'] = [{'profile': 'vmg-bot'}]
        self.configure()
        app = self.app()
        self.run_('R1', 'T1')
        self.run_('R2', 'T2')
        self.assertEqual(self.step(app), [])
        self.assertEqual((self.outbox(app), self.atoll.gets), ([], []))

    def test_only_bots_and_config_reload(self):
        self.configure(only_bots=['grokky'])
        self.marked('T1', 'coily')
        app = self.app()
        self.run_('R1')
        self.assertEqual(self.step(app), [])
        self.configure(only_bots=['grokky', 'coily'])
        self.assertEqual([e['alias'] for e in self.step(app, 1)], ['coily'])
        (self.state / 'config.json').write_text('{broken')
        self.update_run('R1', 'completed')
        self.assertEqual(len(self.step(app, 1)), 1, 'a broken edit keeps the last good config')

    def test_ranky_reports_as_ranky_with_the_ranky_main_key(self):
        self.marked('T1', 'ranky')
        app = self.app()
        self.run_('R1')
        [start] = self.step(app)
        self.assertEqual((start['alias'], self.atoll.requests[-1]['key']), ('ranky', 'sk_test_ranky-main'))


class Delivery(World):
    def refuse_keys(self, *names):
        keys = {f'sk_test_{n}' for n in names}
        self.atoll.respond = lambda key, body: (403, {}, {}) if key in keys else Atoll.accept(key, body)

    def keys(self):
        return [r['key'].removeprefix('sk_test_') for r in self.atoll.requests]

    def test_400_naming_runtime_is_sent_once_more_without_it(self):
        self.marked()
        app = self.app()
        shapes = [{'error': 'Invalid agent event: runtime', 'code': 'INVALID_AGENT_EVENT'},
                  {'error': {'code': 'INVALID_AGENT_EVENT', 'message': 'Invalid agent event: runtime'}}]
        for number, shape in enumerate(shapes):
            self.atoll.respond = lambda key, body, shape=shape: (
                (400, {}, shape) if 'runtime' in body else Atoll.accept(key, body))
            self.run_(f'R{number}')
            first, second = self.step(app, 1)
            self.assertIn('runtime', first)
            self.assertNotIn('runtime', second)
            self.assertEqual(first['event_id'], second['event_id'])
            self.assertEqual(self.outbox(app), [])
            self.update_run(f'R{number}', 'completed')
            self.step(app, 1)
        self.atoll.respond = answer(400, {'error': 'Invalid agent event: thread', 'code': 'INVALID_AGENT_EVENT'})
        self.run_('R9')
        self.assertEqual(len(self.step(app, 1)), 1, 'another 400 is dropped')
        self.assertEqual(self.outbox(app), [])

    def both(self):
        """T1 of tidey, with a run that both keys can see (as with a key for several agents)."""
        self.marked('T1', 'tidey', run=False)
        self.atoll.register('T1', 'tidey', 'tidey-code')

    def test_403_tries_the_next_profile_and_remembers_it(self):
        self.refuse_keys('tidey')
        self.both()
        app = self.app()
        self.run_('R1')
        first, second = self.step(app)
        self.assertEqual(first['event_id'], second['event_id'])
        self.assertEqual((first['alias'], second['alias']), ('tidey', 'tidey-code'))
        self.update_run('R1', 'completed')
        self.step(app, 1)
        self.run_('R2')
        self.step(app, 1)
        self.assertEqual(self.keys(), ['tidey', 'tidey-code', 'tidey-code', 'tidey-code'])

    def test_tidey_and_tidey_code_are_selected_by_their_run(self):
        folder = self.marked('T1', 'tidey', run=False)
        self.atoll.register('T1', 'tidey-code')
        self.marked('T2', 'tidey')
        self.thread('C1', folder, parent='T1', relation='subagent')
        app = self.app()
        for run_id, thread in (('R1', 'T1'), ('R2', 'T2'), ('R3', 'C1')):
            self.run_(run_id, thread)
            self.step(app, 16)
        self.assertEqual(self.keys(), ['tidey-code', 'tidey', 'tidey-code'])
        self.assertNotIn('turn_items', ' '.join(tr.SQL.values()), 'message text is never read')

    def test_all_refused_drops_the_thread_for_six_hours(self):
        self.refuse_keys('tidey', 'tidey-code')
        self.both()
        app = self.app()
        self.run_('R1')
        self.assertEqual(len(self.step(app)), 2)
        self.assertEqual(self.outbox(app), [])
        self.update_run('R1', 'completed')
        self.assertEqual(self.step(app, 60), [])
        self.run_('R2')
        self.assertEqual(self.step(app, 60), [])
        self.atoll.respond = Atoll.accept
        self.update_run('R2', 'completed')
        self.run_('R3')
        self.assertTrue(self.step(app, tr.REFUSED_FOR))

    def test_401_and_a_missing_key_pause_the_profile(self):
        self.profiles['coily'].pop('apiKey')
        self.write_atoll()
        self.atoll.respond = answer(401)
        self.marked('T1')
        self.marked('T2')
        self.marked('T3', 'coily')
        app = self.app()
        for number in (1, 2, 3):
            self.run_(f'R{number}', f'T{number}')
        self.assertEqual(len(self.step(app)), 1)
        self.assertEqual(self.step(app, 899), [])
        self.assertIn('no-key-paused', self.log())
        self.assertNotIn('sk_test_coily', [g['key'] for g in self.atoll.gets])
        self.atoll.respond = Atoll.accept
        self.assertEqual(len(self.step(app, 2)), 2)
        self.assertEqual(self.outbox(app), [])

    def test_429_pauses_the_whole_profile_also_across_a_restart(self):
        self.marked('T1')
        self.marked('T2')
        self.marked('T3', 'coily')
        app = self.app()
        self.atoll.respond = answer(429, headers={'Retry-After': '120'})
        self.run_('R1', 'T1')
        self.assertEqual(len(self.step(app)), 1)
        self.atoll.respond = Atoll.accept
        self.run_('R2', 'T2')
        self.run_('R3', 'T3')
        self.assertEqual([e['alias'] for e in self.step(app, 1)], ['coily'])
        app = self.restart(app)
        self.assertEqual(self.step(app, 117), [])
        self.assertEqual(sorted(e['thread']['id'] for e in self.step(app, 3)), ['T1', 'T2'])

    def test_twenty_events_a_minute_per_profile_the_rest_in_order(self):
        for number in range(13):
            self.marked(f'T{number:02}')
        self.marked('C1', 'coily')
        app = self.app()
        for number in range(13):
            self.run_(f'R{number}', f'T{number:02}')
        self.run_('RC', 'C1')
        first = self.step(app)
        for number in range(13):
            self.update_run(f'R{number}', 'completed')
        self.update_run('RC', 'completed')
        first += self.step(app)
        self.assertEqual(sum(e['alias'] == 'grokky' for e in first), 20)
        self.assertEqual(sum(e['alias'] == 'coily' for e in first), 2, 'each profile has its own minute')
        app = self.restart(app)
        self.assertEqual(self.step(app, 59), [])
        rest = self.step(app, 2)
        self.assertEqual(len(rest), 6)
        events = [e for e in first + rest if e['alias'] == 'grokky']
        for number in range(13):
            mine = [e['kind'] for e in events if e['thread']['id'] == f'T{number:02}']
            self.assertEqual(mine, ['turn_started', 'turn_ended'])

    def test_atoll_down_then_up_keeps_the_order(self):
        self.marked()
        app = self.app()
        self.atoll.respond = answer(503)
        for number in (1, 2):
            self.run_(f'R{number}')
            self.step(app, 400)
            self.update_run(f'R{number}', 'completed')
            self.step(app, 400)
        tried = [r['body'] for r in self.atoll.requests]
        self.assertEqual({b['event_id'] for b in tried}, {tried[0]['event_id']}, 'only the oldest is tried')
        self.assertEqual(self.step(app, 1), [], 'backing off')
        self.atoll.respond = Atoll.accept
        sent = self.step(app, 301)
        self.assertEqual([e['kind'] for e in sent], ['turn_started', 'turn_ended'] * 2)
        self.assertEqual([e['seq'] for e in sent], sorted(e['seq'] for e in sent))
        self.assertEqual(sent[0]['event_id'], tried[0]['event_id'])

    def test_no_answer_backs_off_from_two_seconds(self):
        self.marked()
        app = self.app()
        self.atoll.respond = lambda _key, _body: None
        self.run_('R1')
        self.step(app)
        delays = []
        for _ in range(10):
            [event] = self.outbox(app)
            delays.append(event['next_at'] - self.clock.now)
            self.step(app, delays[-1] + 0.01)
        self.assertTrue(2 <= delays[0] <= 2.5, delays)
        self.assertEqual((delays, round(delays[-1])), (sorted(delays), 300))

    def test_redirects_and_plain_http_are_never_followed(self):
        self.assertIsNone(tr.base_url('http://atollhq.com'))
        self.assertIsNone(tr.base_url('file:///etc/passwd'))
        self.assertEqual(tr.base_url(None), 'https://atollhq.com')
        self.marked()
        app = self.app()
        self.atoll.respond = answer(302, headers={'Location': self.base + '/elsewhere'})
        self.run_('R1')
        self.assertEqual(len(self.step(app)), 1)
        self.assertEqual(len(self.outbox(app)), 1)

    def test_expiry_and_outbox_limit(self):
        self.marked('T1')
        self.marked('T2', 'coily')
        app = self.app()
        self.run_('R1', 'T1')
        self.step(app)                                    # start accepted
        self.atoll.respond = answer(503)
        self.update_run('R1', 'completed')
        self.step(app, 1)
        self.no_posts(app, 'coily')
        self.run_('R2', 'T2')                              # start never posted: Atoll cannot have it
        self.step(app, 1)
        self.update_run('R2', 'completed')
        self.step(app, 1)
        self.assertEqual(len(self.outbox(app)), 3)
        self.clock.now += tr.UNSTARTED_TTL + 1
        app.tracker.maintain()
        self.assertEqual([e['turn_key'] for e in self.outbox(app)], ['R1'])
        self.clock.now += tr.ACCEPTED_TTL
        app.tracker.maintain()
        self.assertEqual(self.outbox(app), [])
        self.assertEqual(app.store.all('SELECT * FROM turns') + app.store.all('SELECT * FROM starts'), [])

    def no_posts(self, app, profile):
        for _ in range(tr.RATE):
            app.store.count(profile, 'post', self.clock.now)

    def outage_after_a_lost_start(self, close):
        """The start is committed and its answer lost, then 25 hours without Atoll while the turn ends."""
        self.marked(run=False)
        run = self.atoll.register('T1')
        app = self.app()
        self.atoll.respond = lambda _key, body: self.atoll.record(body)      # commits, then hangs up
        self.run_('R1')
        self.assertEqual(len(self.step(app)), 1)
        self.atoll.respond = self.atoll.override = answer(503)
        self.update_run('R1', 'completed')
        self.step(app, 1)
        self.assertEqual(len(self.outbox(app)), 2)
        self.clock.now += 25 * 3600
        app.tracker.maintain()
        self.step(app)
        self.assertEqual(len(self.outbox(app)), 2)
        if close:
            self.atoll.close_run(run, 'cancelled')
        self.atoll.respond, self.atoll.override = Atoll.accept, lambda _key, _path: 'default'
        before = len(self.atoll.requests)
        for _ in range(3):
            self.step(app, 301)
        self.assertEqual(self.outbox(app), [])
        return [r['body']['kind'] for r in self.atoll.requests[before:]]

    def test_a_lost_start_keeps_its_end_through_a_day_without_atoll(self):
        self.assertEqual(self.outage_after_a_lost_start(close=False), ['turn_started', 'turn_ended'])

    def test_the_same_when_the_run_was_cancelled_meanwhile(self):
        self.assertEqual(self.outage_after_a_lost_start(close=True), ['turn_ended'])

    def test_a_full_outbox_keeps_a_lost_start_like_an_accepted_one(self):
        self.addCleanup(setattr, tr, 'OUTBOX_MAX', tr.OUTBOX_MAX)
        tr.OUTBOX_MAX = 4
        self.marked('T1')
        self.marked('T2', 'coily')
        self.marked('T3')
        app = self.app()
        self.atoll.respond = answer(503)
        self.run_('R1', 'T1')                              # posted, no answer
        self.step(app)
        self.no_posts(app, 'coily')
        self.run_('R2', 'T2')                              # never posted: Atoll cannot have it
        self.step(app, 1)
        self.update_run('R1', 'completed')
        self.update_run('R2', 'completed')
        self.step(app, 1)
        self.run_('R3', 'T3')
        self.step(app, 1)
        self.assertEqual(sorted(e['turn_key'] for e in self.outbox(app)), ['R1', 'R1', 'R3'])

    def test_a_full_outbox_drops_turns_that_were_never_accepted_first(self):
        self.addCleanup(setattr, tr, 'OUTBOX_MAX', tr.OUTBOX_MAX)
        tr.OUTBOX_MAX = 3
        self.marked('T1')
        self.marked('T2')
        app = self.app()
        self.run_('R1', 'T1')
        self.step(app)
        self.atoll.respond = answer(503)
        self.run_('R2', 'T2')
        self.step(app, 1)
        self.update_run('R2', 'completed')
        self.step(app, 1)
        self.update_run('R1', 'completed')
        self.run_('R3', 'T2')
        self.step(app, 1)
        keys = [e['turn_key'] for e in self.outbox(app)]
        self.assertLessEqual(len(keys), 3)
        self.assertIn('R1', keys)


class Lifecycle(World):
    def test_restart_in_the_middle_of_a_turn(self):
        self.marked()
        app = self.app()
        self.run_('R1')
        [start] = self.step(app)
        app = self.restart(app)
        self.assertEqual(self.step(app, 5), [])
        self.update_run('R1', 'completed')
        [end] = self.step(app, 1)
        self.assertEqual((end['kind'], end['runtime']), ('turn_ended', start['runtime']))

    def test_what_ended_during_downtime(self):
        self.marked()
        app = self.app()
        self.run_('R1')
        self.step(app)
        app.close()
        self.apps.remove(app)
        self.clock.now += 60
        self.update_run('R1', 'completed')
        self.run_('R2', status='completed')               # never seen running
        app = tr.App(self.paths, clock=self.clock)
        self.apps.append(app)
        [end] = self.step(app)
        self.assertEqual((end['kind'], end['runtime']['turn_id']),
                         ('turn_ended', str(uuid.uuid5(tr.NAMESPACE, 'R1'))))

    def test_first_start_reports_no_history(self):
        folder = self.marked()
        self.thread('C1', folder, parent='T1', relation='subagent')
        self.run_('R1', status='completed')
        self.run_('R2')
        self.subagent('S1', 'T1', 'C1', status='completed')
        app = tr.App(self.paths, clock=self.clock)
        self.apps.append(app)
        [start] = self.step(app)
        self.assertEqual(start['runtime']['turn_id'], str(uuid.uuid5(tr.NAMESPACE, 'R2')))

    def test_a_replaced_database_file_is_opened_again(self):
        self.marked()
        app = self.app()
        copy = self.root / 'copy.sqlite'
        shutil.copy(self.root / 't3.sqlite', copy)
        copy.replace(self.root / 't3.sqlite')
        self.t3.close()
        self.t3 = sqlite3.connect(self.root / 't3.sqlite', isolation_level=None)
        self.run_('R1')
        self.assertEqual(len(self.step(app, 1)), 1)

    def test_t3_locked_missing_or_changed_loses_nothing(self):
        self.marked()
        app = self.app()
        self.run_('R1')
        self.t3.execute('BEGIN EXCLUSIVE')
        with self.assertRaises(sqlite3.OperationalError):
            app.tracker.poll()
        self.t3.execute('COMMIT')
        self.t3.execute(f'ALTER TABLE {P}subagents RENAME TO gone')    # fails in the middle of a pass
        with self.assertRaises(sqlite3.OperationalError):
            app.tracker.poll()
        self.assertEqual(self.outbox(app), [])
        self.t3.execute(f'ALTER TABLE gone RENAME TO {P}subagents')
        self.assertEqual(len(self.step(app)), 1)
        (self.root / 't3.sqlite').rename(self.root / 'away')
        with self.assertRaises(OSError):
            app.tracker.poll()

    def test_dry_run_reads_and_decides_but_never_posts(self):
        self.configure(mode='dry-run')
        self.marked('T1')
        self.marked('T2', run=False)
        app = self.app()
        self.run_('R1', 'T1')
        self.run_('R2', 'T2')
        self.assertEqual(self.step(app), [])
        self.step(app, 16)
        self.assertTrue(self.atoll.gets)
        self.assertIn(f'kind=turn_started', self.log())
        self.assertIn(f'model={OPUS} status=- result=would-send', self.log())
        self.assertEqual(self.log().count('result=skip no-run'), 1, 'once, not at every look')
        self.atoll.override = answer(500)
        self.step(app, 16)
        self.assertIn('result=skip unknown', self.log())
        self.atoll.override = lambda _key, _path: 'default'
        self.update_run('R1', 'completed')
        self.assertEqual(self.step(app, 60), [])
        self.assertIn('kind=turn_ended', self.log())
        self.assertEqual((self.atoll.requests, self.outbox(app)), ([], []))

    def test_live_after_dry_run_reports_the_open_turn(self):
        self.configure(mode='dry-run')
        self.marked()
        app = self.app()
        self.run_('R1')
        self.step(app)
        self.configure(mode='live')
        [start] = self.step(app, 1)
        self.assertEqual(start['kind'], 'turn_started')

    def test_off_closes_open_turns_and_on_starts_them_again(self):
        self.marked('T1')
        self.marked('T2')
        app = self.app()
        self.run_('R1', 'T1')
        self.run_('R2', 'T2')
        first = self.step(app)
        self.clock.now += 5
        self.assertEqual(app.close_open(limit=5), (2, 0))
        ends = [r['body'] for r in self.atoll.requests[2:]]
        self.assertEqual([(e['kind'], e['status']) for e in ends], [('turn_ended', 'idle')] * 2)
        self.update_run('R2', 'completed')
        app = self.restart(app)
        [again] = self.step(app, 1)
        self.assertEqual(again['thread']['id'], 'T1')
        start = next(e for e in first if e['thread']['id'] == 'T1')
        self.assertEqual(again['runtime'], start['runtime'])
        self.assertNotIn(again['event_id'], [e['event_id'] for e in first + ends])
        self.assertGreater(again['seq'], max(e['seq'] for e in ends if e['thread']['id'] == 'T1'))
        self.assertEqual(self.step(app, 1), [], 'the run that ended while off is already closed')

    def test_off_with_atoll_down_keeps_the_end_for_the_next_on(self):
        self.marked()
        app = self.app()
        self.run_('R1')
        self.step(app)
        self.atoll.respond = self.atoll.override = answer(503)
        self.assertEqual(app.close_open(limit=0.3), (1, 1))
        self.atoll.respond, self.atoll.override = Atoll.accept, lambda _key, _path: 'default'
        app = self.restart(app)
        events = self.step(app, 301)
        self.assertEqual([e['kind'] for e in events], ['turn_ended', 'turn_started'])

    def test_a_start_and_end_still_waiting_through_off_and_on(self):
        self.marked()
        app = self.app()
        self.atoll.respond = answer(503)
        self.run_('R1')
        self.step(app)
        self.assertEqual(app.close_open(limit=0.3), (1, 2))
        self.atoll.respond = Atoll.accept
        app = self.restart(app)
        events = self.step(app, 301)
        self.assertEqual([e['kind'] for e in events], ['turn_started', 'turn_ended', 'turn_started'])

    def test_nothing_private_leaves_or_is_kept(self):
        folder = self.marked('T1', 'tidey')
        app = self.app()
        self.run_('R1')
        self.step(app)
        self.atoll.respond = answer(503, {'error': 'SECRET-PROMPT'})
        self.status_file(folder, 'needs_input SECRET-NOTE', 1)
        self.clock.now += 2
        self.update_run('R1', 'completed')
        self.step(app)
        bodies = json.dumps([r['body'] for r in self.atoll.requests])
        state = b''.join(p.read_bytes() for p in self.state.glob('state.sqlite*'))
        for text in PRIVATE + [str(folder), str(self.root)]:
            self.assertNotIn(text, bodies)
            self.assertNotIn(text, self.log())
            self.assertNotIn(text.encode(), state)
        for name in ('turn-runtime.log', 'state.sqlite'):
            self.assertEqual((self.state / name).stat().st_mode & 0o777, 0o600, name)


class RunGate(World):
    """Never create a run: send only while Atoll has one, or is certain to refuse."""

    def test_the_fake_server_has_the_creation_rule(self):
        def turn(thread):
            self.clock.now += 1
            now = int(self.clock.now * 1000)
            self.atoll.record({'event_id': str(uuid.uuid4()), 'occurred_at': tr.iso(now), 'seq': now * 1000,
                               'kind': 'turn_ended', 'status': 'idle', 'thread': {'id': thread}})
            created, self.atoll.created = len(self.atoll.created), []
            return bool(created)

        self.atoll.close_run(self.atoll.register('A'), by_event=True)
        self.assertTrue(turn('A'), 'a run that an event closed does not end the thread')
        self.atoll.close_run(self.atoll.register('B'), 'cancelled')
        self.assertFalse(turn('B'), 'the row of the thread is closed: refused')
        self.atoll.close_run(self.atoll.register('C', external=False), 'cancelled')
        self.assertTrue(turn('C'), 'routing alone is forgotten')
        self.atoll.close_run(self.atoll.register('D'), 'cancelled')
        self.atoll.close_run(self.atoll.register('D', external=False), by_event=True)
        self.assertTrue(turn('D'), 'the newest run decides')
        self.atoll.close_run(self.atoll.register('E', linked=False), by_event=True)
        self.assertFalse(turn('E'), 'an unlinked thread')

    def test_no_run_means_no_event_and_a_look_every_15_seconds(self):
        self.marked(run=False)
        app = self.app()
        self.run_('R1')
        looks = []
        for advance in (0, 5, 5, 5, 14, 1):
            self.assertEqual(self.step(app, advance), [])
            looks.append(len(self.atoll.gets))
        self.assertEqual(looks, [1, 1, 1, 2, 2, 3])
        self.update_run('R1', 'completed')
        self.assertEqual(self.step(app, 60), [])
        self.assertEqual((self.atoll.requests, self.outbox(app), len(self.atoll.gets)), ([], [], 3),
                         'no open turn, no read')

    def test_a_run_registered_in_the_middle_of_a_turn(self):
        self.marked(run=False)
        app = self.app()
        started = self.now()
        self.run_('R1')
        self.step(app)
        self.provider_turn('R1:a1', SONNET)
        self.step(app, 7)
        self.atoll.register('T1')
        [start] = self.step(app, 30)
        self.assertEqual((start['kind'], start['occurred_at'], start['runtime']['model']),
                         ('turn_started', started, SONNET))
        self.assertEqual(start['runtime']['turn_id'], str(uuid.uuid5(tr.NAMESPACE, 'R1')))

    def test_a_turn_that_ends_before_its_run_is_seen_sends_nothing(self):
        self.marked(run=False)
        app = self.app()
        self.run_('R1')
        self.step(app)
        self.atoll.register('T1')
        self.update_run('R1', 'completed')
        self.assertEqual(self.step(app, 30), [])

    def closed_run(self, state, by_event=False, respond=None, **shape):
        """A reported turn whose run is closed before it ends. Returns what is posted at its end."""
        self.marked(run=False)
        run = self.atoll.register('T1', **shape)
        app = self.app()
        self.run_('R1')
        self.assertEqual(len(self.step(app)), 1)
        self.atoll.close_run(run, state, by_event)
        if respond:
            self.atoll.respond = respond
        self.update_run('R1', 'completed')
        sent = self.step(app, 20)
        self.assertEqual(self.step(app, 1000), [], 'no retry')
        self.assertEqual(self.outbox(app), [])
        return app, sent

    def test_closed_by_the_agent_one_end_for_202(self):
        _, sent = self.closed_run('succeeded')
        self.assertEqual([e['kind'] for e in sent], ['turn_ended'])

    def test_closed_by_the_agent_one_end_for_409(self):
        refusal = answer(409, {'error': 'The execution of this thread is finished', 'code': 'EXECUTION_THREAD_CLOSED'})
        app, sent = self.closed_run('failed', respond=refusal)
        self.assertEqual(len(sent), 1)
        self.assertIsNone(app.store.meta('last_error'))

    def test_cancelled_run_gets_its_end(self):
        self.assertEqual(len(self.closed_run('cancelled')[1]), 1)

    def test_a_run_closed_by_another_senders_event_gets_no_end(self):
        self.assertEqual(self.closed_run('succeeded', by_event=True)[1], [], 'Atoll would open a new run')

    def reported(self, thread='T1', **shape):
        """A marked thread with a run and a reported start. Returns (app, run)."""
        self.marked(thread, run=False)
        run = self.atoll.register(thread, **shape)
        app = self.app()
        self.run_('R1', thread)
        self.assertEqual(len(self.step(app)), 1)
        return app, run

    def finish(self, app):
        self.update_run('R1', 'completed')
        return [e['kind'] for e in self.step(app, 20)]

    def test_any_newer_event_of_another_sender_withholds_the_end(self):
        app, run = self.reported()
        self.atoll.close_run(run, 'cancelled')
        self.clock.now += 1
        self.atoll.other_event('T1')
        self.assertEqual(self.finish(app), [])
        self.assertEqual(self.outbox(app), [])

    def test_older_cancelled_run_and_a_newer_one_closed_by_an_event(self):
        app, old = self.reported()
        self.atoll.close_run(old, 'cancelled')
        newer = self.atoll.register('T1', external=False)
        self.clock.now += 1
        self.atoll.close_run(newer, by_event=True)
        self.assertEqual(self.finish(app), [])

    def test_the_task_timeline_is_not_read_at_all(self):
        app, run = self.reported()
        self.atoll.close_run(run, by_event=True)
        timeline = [{'events': [{'execution_id': 'unrelated', 'transition_result': 'unchanged'}] * 4}] * 50
        asked = []

        def override(_key, path):
            if 'issue=' in path:
                asked.append(path)
                return 200, {}, {'threads': timeline}
            return 'default'

        self.atoll.override = override
        self.assertEqual((self.finish(app), asked), ([], []))

    def reads_of_the_report(self):
        return sum('agent-events/report' in g['path'] for g in self.atoll.gets)

    def test_a_slow_done_and_a_slow_approval_cannot_hide_that_an_event_closed_the_run(self):
        app, run = self.reported()
        start, now = self.atoll.report[0]['event_id'], int(self.clock.now * 1000)
        run.update(state='succeeded', by_event=True)
        self.atoll.other_event('T1', 'done', at=now - 1000, seq=(now + 5000) * 1000)
        self.atoll.other_event('T1', 'waiting', at=now - 500, seq=(now + 6000) * 1000, kind='approval')
        # What fooled the thread row: our start is still the newest in time, the last word is harmless.
        self.assertEqual((self.atoll.newest('T1')['event_id'], self.atoll.threads['T1']['word']), (start, 'waiting'))
        self.update_run('R1', 'completed')
        self.assertEqual(self.step(app, 60), [])
        self.assertEqual(self.outbox(app), [])

    def test_events_that_close_nothing_do_not_withhold_the_end(self):
        app, run = self.reported()
        self.clock.now += 1
        self.atoll.other_event('T1', 'needs_input', kind='approval')
        self.atoll.other_event('T1', 'waiting')
        self.atoll.other_event('OTHER', 'done')                 # another thread's
        self.atoll.close_run(run, 'cancelled')
        self.assertEqual(self.finish(app), ['turn_ended'])
        self.assertEqual(self.step(app, 1000), [])

    def test_a_done_after_our_start_withholds_the_end(self):
        app, run = self.reported()
        self.clock.now += 1
        run.update(state='succeeded', by_event=True)
        self.atoll.other_event('T1')
        self.assertEqual(self.finish(app), [])
        self.assertEqual(self.outbox(app), [])

    def test_an_event_that_atoll_has_not_applied_holds_the_end_until_it_is(self):
        for number, transition in enumerate(('flag_only', 'applied_succeeded')):
            thread = f'T{number}'
            self.marked(thread, run=False)
            run = self.atoll.register(thread)
            app = self.app()
            self.run_(f'R{number}', thread)
            self.step(app, 11)
            row = self.atoll.other_event(thread, applied=False)
            self.atoll.close_run(run, 'cancelled')
            self.update_run(f'R{number}', 'completed')
            self.assertEqual(self.step(app, 20), [])
            self.assertEqual(len(self.outbox(app)), 1, 'held')
            row['transition'] = transition
            sent = [e['kind'] for e in self.step(app, 400)]
            self.assertEqual(sent, ['turn_ended'] if transition == 'flag_only' else [])
            self.assertEqual(self.outbox(app), [])

    def test_an_old_done_with_the_time_and_number_of_our_start_makes_no_run(self):
        self.marked(run=False)
        self.run_('R1', offset=-1200)
        boundary = int((self.clock.now - 1200) * 1000)
        self.atoll.links['T1'] = 'I1'
        self.clock.now -= 600
        old = self.atoll.other_event('T1', at=boundary, seq=boundary * 1000, applied=False)
        self.clock.now += 600
        run = self.atoll.register('T1')
        run['issue_id'] = self.atoll.links['T1'] = 'I1'
        app = self.app()
        [start] = self.step(app)
        ours = next(r for r in self.atoll.report if r['event_id'] == start['event_id'])
        self.assertEqual((ours['transition'], ours['seq']), ('applied_running', old['seq']))
        old['transition'] = 'applied_succeeded'               # both are current: the replay still applies
        run.update(state='succeeded', by_event=True)
        self.update_run('R1', 'completed')
        self.assertEqual(self.step(app, 60), [])
        self.assertEqual((self.outbox(app), self.atoll.created), ([], []))

    def test_a_start_that_atoll_did_not_apply_is_no_proof_for_a_closed_run(self):
        for number, transition in enumerate((None, 'stale', 'unchanged')):
            thread = f'T{number}'
            self.marked(thread, run=False)
            run = self.atoll.register(thread)
            app = self.app()
            self.run_(f'R{number}', thread)
            [start] = self.step(app, 11)
            next(r for r in self.atoll.report if r['event_id'] == start['event_id'])['transition'] = transition
            self.atoll.close_run(run, 'cancelled')
            self.update_run(f'R{number}', 'completed')
            sent = [e['kind'] for e in self.step(app, 400)]
            self.assertEqual(sent, ['turn_ended'] if transition == 'unchanged' else [])
            self.assertEqual(self.outbox(app), [])

    def test_an_old_done_replayed_after_a_late_start_makes_no_run(self):
        self.marked(run=False)
        self.run_('R1', offset=-1200)
        self.atoll.links['T1'] = 'I1'
        self.clock.now -= 600
        old = self.atoll.other_event('T1', applied=False)     # recorded, but its transition call failed
        self.clock.now += 600
        run = self.atoll.register('T1')
        run['issue_id'] = self.atoll.links['T1'] = 'I1'
        app = self.app()
        [start] = self.step(app)
        ours = next(r for r in self.atoll.report if r['event_id'] == start['event_id'])
        self.assertEqual(ours['transition'], 'stale')
        old['transition'] = 'applied_succeeded'               # the replay closes the run, outside the report
        run.update(state='succeeded', by_event=True)
        self.update_run('R1', 'completed')
        self.assertEqual(self.step(app, 60), [])
        self.assertEqual((self.outbox(app), self.atoll.created), ([], []))

    def pages(self, limit):
        self.addCleanup(setattr, tr, 'REPORT_LIMIT', tr.REPORT_LIMIT)
        tr.REPORT_LIMIT = limit

    def paged(self, others, last=None):
        """A closed run with that many foreign events after our start. Returns (app, what is sent)."""
        app, run = self.reported()
        for _ in range(others):
            self.clock.now += 1
            self.atoll.other_event('T1', 'needs_input', kind='approval')
        if last:
            self.clock.now += 1
            self.atoll.other_event('T1', last)
        self.atoll.close_run(run, 'cancelled')
        return app, self.finish(app)

    def test_a_report_of_several_pages_is_read_to_its_end(self):
        self.pages(3)
        self.assertEqual(self.paged(6)[1], ['turn_ended'])
        self.assertEqual(self.reads_of_the_report(), 3)

    def test_a_done_on_a_later_page_withholds_the_end(self):
        self.pages(3)
        self.assertEqual(self.paged(6, last='done')[1], [])

    def test_more_than_ten_pages_are_unknown(self):
        self.pages(2)
        app, sent = self.paged(15)
        self.assertEqual((sent, len(self.outbox(app)), self.reads_of_the_report()), ([], 1, 10))

    def test_pages_that_do_not_move_on_are_unknown(self):
        self.pages(1)                                         # the row read last comes again, alone
        app, sent = self.paged(3)
        self.assertEqual((sent, len(self.outbox(app)), self.reads_of_the_report()), ([], 1, 2))

    def test_a_start_that_a_whole_report_does_not_have_gets_no_end(self):
        app, run = self.reported()
        del self.atoll.report[0]
        self.atoll.close_run(run, 'cancelled')
        self.assertEqual(self.finish(app), [])
        self.assertEqual(self.outbox(app), [])

    def test_a_clock_a_few_minutes_off_still_finds_the_start(self):
        for number, (skew, expected) in enumerate(((-240, ['turn_ended']), (240, ['turn_ended']), (-600, []))):
            thread, self.atoll.skew = f'T{number}', skew       # -600: this machine is 10 minutes ahead
            self.marked(thread, run=False)
            run = self.atoll.register(thread)
            app = self.app()
            self.run_(f'R{number}', thread)
            self.step(app, 11)
            self.atoll.close_run(run, 'cancelled')
            self.update_run(f'R{number}', 'completed')
            self.assertEqual((skew, [e['kind'] for e in self.step(app, 20)]), (skew, expected))

    def test_a_failed_or_odd_report_sends_nothing(self):
        app, run = self.reported()
        self.atoll.close_run(run, 'cancelled')
        row = {k: v for k, v in self.atoll.report[0].items() if k != 'seq'}
        whole = {'truncated': False, 'events': [row]}
        bad = [answer(500), answer(403), answer(404), answer(200, b'{"events": ['), answer(200, {'events': [row]}),
               answer(200, dict(whole, truncated='no')), answer(200, dict(whole, events='x')), lambda *_: None]
        for name in row:
            if name in ('event_id', 'thread_id', 'received_at', 'transition'):
                missing = {k: v for k, v in row.items() if k != name}
                bad += [answer(200, dict(whole, events=[missing])),
                        answer(200, dict(whole, events=[dict(row, **{name: 7})]))]
        self.update_run('R1', 'completed')
        for number, response in enumerate(bad):
            self.atoll.override = lambda key, path, response=response: (
                response(key, path) if 'report' in path else 'default')
            self.assertEqual((number, self.step(app, 400)), (number, []))
            self.assertEqual(len(self.outbox(app)), 1)
        self.atoll.override = lambda _key, _path: 'default'
        self.assertEqual([e['kind'] for e in self.step(app, 400)], ['turn_ended'])

    def test_a_slow_done_of_another_sender_that_looks_older_withholds_the_end(self):
        app, run = self.reported()
        # A hook's `done` of the turn before: older in time than our start, sent after it. Atoll takes it
        # (its number is higher) and closes the run, while our start stays the newest in time.
        now = int(self.clock.now * 1000)
        run.update(state='succeeded', by_event=True)
        self.atoll.other_event('T1', at=now - 1000, seq=(now + 5000) * 1000)
        self.assertEqual(self.finish(app), [])

    def test_a_late_registered_run_after_a_newer_event_stays_in_order(self):
        self.marked(run=False)
        app = self.app()
        self.run_('R1')
        self.step(app)
        self.clock.now += 30
        self.atoll.other_event('T1', 'needs_input')      # an approval ping, before any run
        ping = self.atoll.threads['T1']
        self.atoll.register('T1')
        [start] = self.step(app, 16)
        self.assertLess((start['seq'], start['occurred_at']), (ping['seq'], ping['occurred_at']))
        self.assertEqual(self.atoll.threads['T1'], ping, 'stale for Atoll: both older')

    def close_then_accept(self, run, state, by_event=False):
        """The run closes between the read and the moment Atoll has the event."""
        def respond(key, body):
            if Atoll.active(run):
                self.atoll.close_run(run, state, by_event)
            return Atoll.accept(key, body)
        self.atoll.respond = respond

    def test_own_run_closed_between_the_read_and_the_post(self):
        for number, state in enumerate(('succeeded', 'failed', 'cancelled')):
            thread = f'T{number}'
            self.marked(thread, run=False)
            run = self.atoll.register(thread)
            app = self.app()
            self.close_then_accept(run, state)
            self.run_(f'R{number}', thread)
            [start] = self.step(app, 11)              # tearDown: refused, no run was made
            self.assertEqual((start['thread']['id'], run['state']), (thread, state))
            self.update_run(f'R{number}', 'completed')
            self.step(app, 11)

    def test_own_run_closed_between_the_read_and_the_post_of_a_change_and_an_end(self):
        app, run = self.reported()
        self.close_then_accept(run, 'succeeded')
        self.provider_turn('R1:a1', SONNET)
        self.assertEqual(len(self.step(app, 11)), 1)
        self.assertEqual(self.finish(app), ['turn_ended'])

    def test_a_run_held_by_routing_alone_gets_no_post_at_all(self):
        self.marked(run=False)
        run = self.atoll.register('T1', external=False)
        app = self.app()
        self.close_then_accept(run, 'succeeded', by_event=True)
        self.run_('R1')
        self.step(app)
        self.provider_turn('R1:a1', SONNET)
        self.step(app, 16)
        self.assertEqual(self.finish(app), [])
        self.assertEqual(self.atoll.requests, [])
        self.assertIn('result=skip no-run', self.log())

    def test_an_own_run_replaced_by_routing_alone_gets_no_more_events(self):
        app, run = self.reported()
        self.atoll.close_run(run, 'cancelled')
        self.atoll.register('T1', external=False)
        self.provider_turn('R1:a1', SONNET)
        self.assertEqual(self.step(app, 16), [])
        self.assertEqual(self.finish(app), [])

    def test_a_child_under_a_routing_only_ancestor_run_still_reports(self):
        self.marked(run=False)
        self.atoll.register('T1', external=False)
        self.child()
        app = self.app()
        self.run_('R1', 'C1')
        [start] = self.step(app)
        self.assertEqual(start['thread'], {'id': 'C1', 'parent_id': 'T1'})
        self.assertEqual(self.finish(app), ['turn_ended'])

    # -- posted, but no answer -------------------------------------------------------------------

    def commit_and_hang_up(self, _key, body):
        self.atoll.record(body)
        return None

    def lost_start(self, respond):
        self.marked(run=False)
        run = self.atoll.register('T1')
        app = self.app()
        self.atoll.respond = respond
        self.run_('R1')
        self.assertEqual(len(self.step(app)), 1)
        self.atoll.close_run(run, 'cancelled')
        self.update_run('R1', 'completed')
        self.atoll.respond = Atoll.accept
        return app

    def test_lost_response_then_cancelled_gives_one_end(self):
        app = self.lost_start(self.commit_and_hang_up)
        self.assertEqual([e['kind'] for e in self.step(app, 20)], ['turn_ended'])
        self.assertEqual(self.step(app, 1000), [])
        self.assertEqual(self.outbox(app), [])

    def test_lost_response_then_restart_then_cancelled_gives_one_end(self):
        app = self.restart(self.lost_start(self.commit_and_hang_up))
        self.assertEqual([e['kind'] for e in self.step(app, 20)], ['turn_ended'])

    def test_start_dropped_before_the_turn_ends_keeps_the_end(self):
        self.marked(run=False)
        run = self.atoll.register('T1')
        app = self.app()
        self.atoll.respond = self.commit_and_hang_up
        self.run_('R1')
        self.step(app)
        self.atoll.respond = Atoll.accept
        self.atoll.close_run(run, 'cancelled')
        self.assertEqual(self.step(app, 20), [], 'the start is dropped, the turn runs on')
        app = self.restart(app)
        self.assertEqual(self.finish(app), ['turn_ended'])

    def test_a_start_that_never_arrived_gets_no_end(self):
        app = self.lost_start(lambda _key, _body: None)
        self.assertEqual(self.step(app, 20), [])
        self.assertEqual(self.outbox(app), [])

    def test_a_start_that_never_arrived_gets_no_end_after_earlier_turns(self):
        app, run = self.reported()
        self.finish(app)
        self.atoll.respond = lambda _key, _body: None
        self.run_('R2')
        self.assertEqual(len(self.step(app, 11)), 1)
        self.atoll.respond = Atoll.accept
        self.atoll.close_run(run, 'cancelled')
        self.update_run('R2', 'completed')
        self.assertEqual(self.step(app, 20), [])

    def test_a_refused_start_gets_no_end(self):
        for number, status in enumerate((400, 404, 409)):
            thread = f'T{number}'
            self.marked(thread, run=False)
            run = self.atoll.register(thread)
            app = self.app()
            self.atoll.respond = answer(status, {'code': 'EXECUTION_THREAD_CLOSED'} if status == 409 else None)
            self.run_(f'R{number}', thread)
            self.assertEqual(len(self.step(app, 11)), 1)
            self.atoll.respond = Atoll.accept
            self.atoll.close_run(run, 'cancelled')
            self.update_run(f'R{number}', 'completed')
            self.assertEqual(self.step(app, 20), [])

    def test_a_lost_model_change_does_not_lose_the_end(self):
        app, run = self.reported()
        self.atoll.respond = lambda _key, _body: None
        self.provider_turn('R1:a1', SONNET)
        self.step(app, 11)
        self.atoll.respond = Atoll.accept
        self.atoll.close_run(run, 'cancelled')
        self.assertEqual(self.finish(app), ['turn_ended'])

    def test_a_crash_between_post_and_answer_is_remembered(self):
        def crash(*_args):
            raise OSError('stopped here')

        self.marked(run=False)
        run = self.atoll.register('T1')
        app = self.app()
        app.sender.settle = crash
        self.atoll.respond = lambda key, body: (self.atoll.record(body), Atoll.accept(key, body))[1]
        self.run_('R1')
        with self.assertRaises(OSError):
            self.step(app)
        app = self.restart(app)
        self.atoll.respond = Atoll.accept
        self.atoll.close_run(run, 'cancelled')
        self.assertEqual(self.finish(app), ['turn_ended'])

    def test_503_on_a_closed_run_end_is_sent_again_after_a_new_look(self):
        app, run = self.reported()
        self.atoll.close_run(run, 'cancelled')
        self.atoll.respond = answer(503)
        self.assertEqual(self.finish(app), ['turn_ended'])
        looks = len(self.atoll.gets)
        self.atoll.respond = Atoll.accept
        self.assertEqual([e['kind'] for e in self.step(app, 20)], ['turn_ended'])
        self.assertEqual(self.atoll.requests[-1]['body']['event_id'], self.atoll.requests[-2]['body']['event_id'])
        new = [g['path'].split(f'{ORG}/')[1].split('?')[0].split('/')[0] for g in self.atoll.gets[looks:]]
        self.assertEqual(new, ['executions', 'executions', 'agent-events'], 'runs, the run, the report')
        self.assertEqual(self.outbox(app), [])

    def test_a_failed_or_partial_read_sends_nothing_and_is_tried_again(self):
        self.marked(run=False)
        run = self.atoll.register('T1')
        item = {'id': run['id'], 'state': 'running', 'routing': run['routing']}

        def slow(_key, _path):
            time.sleep(0.4)
            return 'default'

        bad = [answer(500), answer(403), slow, answer(200, b'{"executions": ['), answer(200, []),
               answer(200, {'executions': 'x', 'total': 1}), answer(200, {'executions': []}),
               lambda _key, path: (200, {}, {'executions': [item] if path.endswith('offset=0') else [], 'total': 2}),
               lambda _key, path: (200, {}, {'executions': [item], 'total': 2}), lambda _key, _path: None]
        app = self.app()
        app.sender.timeout = 0.2
        self.run_('R1')
        for override in bad:
            self.atoll.override = override
            self.assertEqual(self.step(app, 16), [])
        self.assertIn('result=skip unknown', self.log())
        self.atoll.override = lambda _key, _path: 'default'
        self.assertEqual(len(self.step(app, 16)), 1)

    def test_an_unknown_answer_keeps_a_queued_event_with_backoff(self):
        self.marked()
        app = self.app()
        self.run_('R1')
        self.step(app)
        self.atoll.override = answer(500)
        self.update_run('R1', 'completed')
        self.assertEqual(self.step(app, 20), [])
        [event] = self.outbox(app)
        self.assertEqual(event['attempts'], 1)
        self.atoll.override = lambda _key, _path: 'default'
        self.assertEqual([e['kind'] for e in self.step(app, 11)], ['turn_ended'])

    def test_run_closed_while_the_start_waits_drops_it_until_a_new_run(self):
        self.marked(run=False)
        run = self.atoll.register('T1')
        app = self.app()
        self.atoll.respond = answer(503)
        self.run_('R1')
        [first] = self.step(app)
        self.atoll.respond = Atoll.accept
        self.atoll.close_run(run, by_event=True)
        self.assertEqual(self.step(app, 60), [])
        self.assertEqual(self.outbox(app), [])
        self.assertEqual(self.step(app, 60), [])
        self.atoll.register('T1')
        [again] = self.step(app, 16)
        self.assertEqual((again['kind'], again['runtime']['turn_id']), ('turn_started', first['runtime']['turn_id']))
        self.assertGreater(again['seq'], first['seq'])

    def test_a_replay_after_downtime_asks_again(self):
        self.marked('T1', run=False)
        self.marked('T2', run=False)
        never, accepted = self.atoll.register('T1'), self.atoll.register('T2')
        app = self.app()
        self.run_('R2', 'T2')
        self.step(app)
        self.atoll.respond = answer(503)
        self.run_('R1', 'T1')
        self.update_run('R2', 'completed')
        self.step(app)
        app.close()
        self.apps.remove(app)
        self.atoll.respond = Atoll.accept
        self.atoll.close_run(never, by_event=True)
        self.atoll.close_run(accepted, by_event=True)
        app = self.app()
        self.assertEqual(self.step(app, 600), [])
        self.assertEqual(self.outbox(app), [])

    def test_another_thread_or_no_routing_is_no_run(self):
        self.marked(run=False)
        self.atoll.register('OTHER')
        self.atoll.register('T1', routing=False)
        app = self.app()
        self.run_('R1')
        self.assertEqual(self.step(app), [])

    def test_more_than_a_hundred_active_runs(self):
        self.marked(run=False)
        for number in range(150):
            self.atoll.register(f'X{number}')
        self.atoll.register('T1')
        app = self.app()
        self.run_('R1')
        self.assertEqual(len(self.step(app)), 1)
        self.assertEqual([g['path'].rsplit('=', 1)[1] for g in self.atoll.gets], ['0', '100'])

    def child(self, parent='T1', thread='C1'):
        self.thread(thread, self.root / 'worktrees' / 'T1', parent=parent, relation='subagent')

    def test_sub_agent_without_an_active_ancestor_run_sends_nothing(self):
        self.marked(run=False)
        self.child()
        app = self.app()
        self.run_('R1', 'C1')
        self.assertEqual(self.step(app), [])

    def test_sub_agent_with_its_own_task_link_needs_its_own_run(self):
        self.marked()
        self.child()
        self.atoll.links['C1'] = 'another-issue'
        app = self.app()
        self.run_('R1', 'C1')
        self.assertEqual(self.step(app), [])
        self.assertEqual(self.step(app, 30), [])
        self.atoll.register('C1')
        [start] = self.step(app, 16)
        self.assertEqual(start['thread'], {'id': 'C1', 'parent_id': 'T1'})

    def test_sub_agent_counts_for_a_grandparent_and_ends_after_its_run(self):
        self.marked(run=False)
        run = self.atoll.register('T1')
        self.child(thread='M1')
        self.child(parent='M1')
        app = self.app()
        self.run_('R1', 'C1')
        [start] = self.step(app)
        self.assertEqual(start['thread'], {'id': 'C1', 'parent_id': 'M1'})
        self.atoll.close_run(run, by_event=True)
        self.update_run('R1', 'completed')
        [end] = self.step(app, 20)
        self.assertEqual((end['kind'], end['thread']), ('turn_ended', start['thread']))

    def test_the_link_of_a_sub_agent_is_read_last_before_every_send(self):
        self.marked(run=False)
        self.atoll.register('T1')
        self.child()
        app = self.app()
        order = []
        self.atoll.override = lambda _key, path: order.append('link' if 'thread_id=' in path else 'runs') or 'default'
        self.atoll.respond = lambda key, body: order.append(body['kind']) or Atoll.accept(key, body)
        self.run_('R1', 'C1')
        self.step(app)
        self.provider_turn('R1:a1', SONNET)
        self.step(app, 1)
        self.finish(app)
        # Each send follows its own read of the link, also within the 10 s that the runs are kept.
        self.assertEqual(order, ['runs', 'link', 'link', 'turn_started', 'link', 'turn_started',
                                 'link', 'turn_ended'])

    def test_a_link_answer_older_than_two_seconds_is_not_sent_on(self):
        self.marked(run=False)
        self.atoll.register('T1')
        self.child()
        app = self.app()
        slow = [True]

        def override(_key, path):
            if 'thread_id=' in path and slow[0]:
                self.clock.now += 2.5
            return 'default'

        self.atoll.override = override
        self.run_('R1', 'C1')
        self.assertEqual(self.step(app), [])
        self.assertIn('result=skip stale', self.log())
        slow[0] = False
        self.assertEqual(len(self.step(app, 11)), 1)

    def test_a_sub_agent_linked_before_the_send_gets_nothing(self):
        self.marked(run=False)
        self.atoll.register('T1')
        self.child()
        app = self.app()
        self.run_('R1', 'C1')
        self.step(app)
        self.atoll.links['C1'] = 'linked-by-hand'
        self.assertEqual(self.finish(app), [])

    def test_thirty_reads_a_minute_per_profile(self):
        self.marked()
        app = self.app()
        for number in range(35):
            self.child(thread=f'C{number:02}')
            self.run_(f'R{number}', f'C{number:02}')
        self.step(app)
        self.assertEqual(len(self.atoll.gets), 30)
        self.assertEqual(self.step(app, 30), [])
        self.assertEqual(len(self.atoll.gets), 30)
        for _ in range(4):                     # two reads of the link for each start
            self.step(app, 61)
        self.assertEqual(len({r['body']['thread']['id'] for r in self.atoll.requests}), 35)

    def test_slow_reads_for_a_closed_run_are_made_again(self):
        app, run = self.reported()
        self.atoll.close_run(run, 'cancelled')
        slow = []

        def override(_key, path):
            if 'report' in path and not slow:
                slow.append(path)
                self.clock.now += 11
            return 'default'

        self.atoll.override = override
        looks = len(self.atoll.gets)
        self.assertEqual(self.finish(app), [])
        self.assertEqual([e['kind'] for e in self.step(app, 11)], ['turn_ended'])
        self.assertEqual(sum('report' in g['path'] for g in self.atoll.gets[looks:]), 2)

    def test_reads_older_than_ten_seconds_are_made_again_before_a_post(self):
        self.marked()
        self.child()
        app = self.app()
        reads = []

        def slow_link(_key, path):
            if 'thread_id=' in path:
                reads.append(path)
                if len(reads) == 2:               # the send's own read: the runs are now too old
                    self.clock.now += 11
            return 'default'

        self.atoll.override = slow_link
        self.run_('R1', 'C1')
        self.assertEqual(self.step(app), [])
        self.assertEqual(len(self.step(app, 11)), 1)
        self.assertEqual(sum('executions?' in g['path'] for g in self.atoll.gets), 2)

    def test_429_on_a_read_pauses_the_profile(self):
        self.marked()
        app = self.app()
        self.atoll.override = answer(429, headers={'Retry-After': '100'})
        self.run_('R1')
        self.step(app)
        self.atoll.override = lambda _key, _path: 'default'
        self.assertEqual(self.step(app, 99), [])
        self.assertEqual(len(self.atoll.gets), 1)
        self.assertEqual(len(self.step(app, 2)), 1)


class Process(World):
    """The real program, real time."""

    def setUp(self):
        super().setUp()
        self.clock.now = time.time()
        self.configure(poll_seconds=0.2)
        self.env = {'PATH': os.environ['PATH'], 'HOME': str(self.root), 'GROKBOT_TURN_DIR': str(self.state),
                    'GROKBOT_T3_DB': str(self.paths.t3), 'GROKBOT_REGISTRY_DB': str(self.paths.registry),
                    'GROKBOT_ATOLL_CONFIG': str(self.paths.atoll), 'PYTHONDONTWRITEBYTECODE': '1'}
        self.release = threading.Event()
        self.addCleanup(self.release.set)

    def start(self):
        child = subprocess.Popen([sys.executable, str(PROGRAM)], env=self.env, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.end, child)
        return child

    def end(self, child):
        if child.poll() is None:
            child.kill()
        child.wait()
        child.stderr.close()

    def wait(self, ready, seconds=10):
        limit = time.monotonic() + seconds
        while not ready():
            self.assertLess(time.monotonic(), limit, self.log())
            time.sleep(0.02)

    def stop(self, child):
        began = time.monotonic()
        child.send_signal(signal.SIGTERM)
        self.assertEqual(child.wait(timeout=5), 0, self.log())
        self.assertLess(time.monotonic() - began, 3)

    def test_hanging_send_second_copy_stop_and_restart(self):
        self.marked('T1')
        self.marked('T2')

        def respond(key, body):
            if body['thread']['id'] == 'T1':
                self.release.wait(20)
            return Atoll.accept(key, body)

        self.atoll.respond = respond
        child = self.start()
        self.wait(lambda: 'service started' in self.log())
        self.run_('R1', 'T1')
        self.wait(lambda: self.atoll.requests)
        self.run_('R2', 'T2')                               # polling and other threads go on
        self.wait(lambda: len(self.atoll.requests) == 2)
        arguments = subprocess.run(['ps', '-o', 'args=', '-p', str(child.pid)], capture_output=True, text=True).stdout
        self.assertIn('turn_runtime.py', arguments)
        self.assertNotIn('sk_test', arguments)
        second = subprocess.run([sys.executable, str(PROGRAM)], env=self.env, capture_output=True, text=True,
                                timeout=10)
        self.assertEqual((second.returncode, second.stderr.strip()), (1, 'turn-runtime: another copy is running'))
        self.stop(child)                                    # with a request still hanging
        self.release.set()
        child = self.start()
        self.wait(lambda: len(self.atoll.requests) == 3)    # the unanswered event again, same id
        self.assertEqual(self.atoll.requests[2]['body']['event_id'], self.atoll.requests[0]['body']['event_id'])
        time.sleep(0.5)
        self.assertEqual(len(self.atoll.requests), 3)
        status = subprocess.run([sys.executable, str(PROGRAM), '--status'], env=self.env, capture_output=True,
                                text=True, check=True).stdout
        self.assertIn('mode:        live', status)
        self.assertIn('open turns:  2', status)
        self.assertNotIn('sk_test', status)
        self.stop(child)

    def test_missing_t3_database_does_not_stop_the_service(self):
        self.env['GROKBOT_T3_DB'] = str(self.root / 'nowhere.sqlite')
        child = self.start()
        self.wait(lambda: 'poll-error FileNotFoundError' in self.log())
        time.sleep(1.5)
        self.assertEqual(self.log().count('poll-error'), 1, 'once a minute')
        self.assertNotIn('nowhere', self.log())
        self.stop(child)


class Control(unittest.TestCase):
    """turn-runtime.sh with a fake systemctl and a temporary HOME."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='turn-runtime-sh-')
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        bin_dir = self.home / 'bin'
        bin_dir.mkdir()
        fake = bin_dir / 'systemctl'
        fake.write_text('#!/bin/sh\necho "$*" >> "$HOME/systemctl.log"\n'
                        'case "$2" in\n'
                        '  restart) touch "$HOME/active" ;;\n'
                        '  disable) rm -f "$HOME/active" ;;\n'
                        '  is-active) [ -f "$HOME/active" ] && echo active || { echo inactive; exit 3; } ;;\n'
                        '  is-enabled) [ -f "$HOME/active" ] && echo enabled || { echo disabled; exit 1; } ;;\n'
                        'esac\n')
        fake.chmod(0o700)
        self.env = {'PATH': f"{bin_dir}:{os.environ['PATH']}", 'HOME': str(self.home),
                    'PYTHONDONTWRITEBYTECODE': '1'}
        self.dir = self.home / '.grokbot-hooks' / 'turn-runtime'
        self.unit = self.home / '.config' / 'systemd' / 'user' / 'grokbot-turn-runtime.service'

    def sh(self, *args, script=None, code=0):
        script = script or REPO / 'turn-runtime' / 'turn-runtime.sh'
        done = subprocess.run(['bash', str(script), *args], env=self.env, capture_output=True, text=True, timeout=40)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done.stdout

    def calls(self):
        path = self.home / 'systemctl.log'
        return path.read_text().splitlines() if path.exists() else []

    def test_install_on_off_uninstall(self):
        self.assertIn('Not installed', self.sh('status'))
        self.assertIn('Not installed', self.sh('off'))
        self.sh('install')
        self.assertEqual(self.calls(), ['--user daemon-reload'], 'install does not start anything')
        self.assertEqual(self.dir.stat().st_mode & 0o777, 0o700)
        modes = {p.name: p.stat().st_mode & 0o777 for p in self.dir.iterdir()}
        self.assertEqual(modes, {'turn_runtime.py': 0o700, 'turn-runtime.sh': 0o700, 'config.json': 0o600,
                                 'config.example.json': 0o600, 'grokbot-turn-runtime.service': 0o600})
        unit = self.unit.read_text()
        self.assertIn(f'ExecStart=/usr/bin/env python3 "{self.dir}/turn_runtime.py"', unit)
        for line in ('Restart=always', 'RestartSec=10', 'Nice=10', 'MemoryMax=200M', 'CPUQuota=25%',
                     'NoNewPrivileges=yes'):
            self.assertIn(line, unit)
        self.assertNotIn('t3code.service', unit.split('[Unit]')[1])
        config = json.loads((self.dir / 'config.json').read_text())
        self.assertEqual((config['mode'], config['only_bots'], len(config['bots'])), ('dry-run', ['grokky'], 21))
        self.assertEqual(config['allowed_orgs'], [ORG])

        (self.dir / 'config.json').write_text(json.dumps(dict(config, only_bots='*')))
        installed = self.dir / 'turn-runtime.sh'
        self.sh('install')
        self.sh('install', script=installed)
        self.assertEqual(json.loads((self.dir / 'config.json').read_text())['only_bots'], '*')

        for _ in range(2):
            self.assertIn('mode:        dry-run', self.sh('on', script=installed))
        status = self.sh('status', script=installed)
        for line in ('service:     active (enabled)', 'bots:        *', 'open turns:  0', 'outbox:      0',
                     'last error:  none'):
            self.assertIn(line, status)
        self.assertIn('No log yet', self.sh('log', script=installed))
        for _ in range(2):
            self.assertIn('Off.', self.sh('off', script=installed))
        self.assertIn('service:     inactive (disabled)', self.sh('status', script=installed))
        self.assertIn('--user disable --now grokbot-turn-runtime.service', self.calls())

        self.sh('uninstall', script=installed)
        self.assertFalse(self.unit.exists())
        self.assertFalse((self.dir / 'turn_runtime.py').exists())
        self.assertTrue((self.dir / 'config.json').exists())
        self.assertTrue((self.dir / 'state.sqlite').exists())
        self.sh('uninstall', '--purge')
        self.assertFalse(self.dir.exists())
        self.sh('bogus', code=2)


if __name__ == '__main__':
    unittest.main(verbosity=1)
