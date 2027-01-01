#!/usr/bin/env python3
"""Turn runtime reporter (docs/turn-runtime.md) against a fixture T3 database and a fake Atoll on loopback.

The fake Atoll keeps runs, thread links and what each thread row keeps of its events, and has the real rules
of what a turn event does to a run. Every test fails when an event of the service changes a run's state or
makes a new run.

The poll and the sender are driven step by step with an injected clock; a few tests at the end run the
real program and the control script (with a fake systemctl and a temporary HOME). Nothing here reads
real paths or leaves loopback.
"""
import contextlib
import io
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


# apply_agent_event_transition: the state a turn_ended asks for. Any other word asks for none.
TARGETS = {'milestone': 'waiting', 'idle': 'waiting', 'waiting': 'waiting', 'needs_input': 'needs_human',
           'done': 'succeeded', 'failed': 'failed'}
CLOSED = ('succeeded', 'failed', 'cancelled')


class Atoll(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(('127.0.0.1', 0), Handler)
        self.requests, self.gets, self.created, self.changed = [], [], [], []
        self.runs, self.links, self.threads, self.recorded = [], {}, {}, set()
        self.clock = time.time
        self.respond = self.accept
        self.override = lambda _key, _path: 'default'
        threading.Thread(target=self.serve_forever, args=(0.05,), daemon=True).start()

    def register(self, thread, *owners, state='running', routing=True, external=True, linked=True):
        """A run for a thread. external=False: it holds the thread by its routing only."""
        run = {'id': str(uuid.uuid4()), 'owners': owners or ('grokky',), 'state': state,
               'routing': {'harness': 't3', 'thread_id': thread} if routing else None,
               'harness_kind': 't3' if external else None, 'external_run_id': thread if external else None,
               'by_event': False}
        self.runs.append(run)
        if linked:
            self.links.setdefault(thread, str(uuid.uuid4()))
        return run

    def store_event(self, thread, at, seq, word):
        """record_agent_event: stale only when neither seq nor time is newer. What is not stale moves the
        thread row."""
        last = self.threads.get(thread)
        if not (last and seq <= last['seq'] and at <= last['occurred_at']):
            self.threads[thread] = {'seq': seq, 'occurred_at': at, 'word': word}

    def other_event(self, thread, word='done'):
        """An event of another sender (a hook), after all that the thread has."""
        last = self.threads.get(thread)
        now = max(int(self.clock() * 1000), last['seq'] // 1000 + 1 if last else 0)
        self.store_event(thread, tr.iso(now), now * 1000, word)

    def close_run(self, run, state='succeeded', by_event=False):
        """Closed by the agent, or by another sender's event (`done`, `failed`)."""
        run.update(state=state, by_event=by_event)
        if by_event:
            self.other_event(run['routing']['thread_id'] if run['routing'] else run['external_run_id'],
                             'failed' if state == 'failed' else 'done')

    def record(self, body):
        """What the database does with a turn event: apply_agent_event_transition, then
        find_or_create_execution_for_thread. Returns the result; state changes and new runs are noted."""
        thread = body['thread']['id']
        if body['event_id'] in self.recorded:
            return 'duplicate'                   # a repeat moves nothing
        self.recorded.add(body['event_id'])
        start = body['kind'] == 'turn_started'
        word = 'running' if start else body['status'].split()[0]
        self.store_event(thread, body['occurred_at'], body['seq'], word)
        last = self.threads[thread]
        if thread not in self.links:
            return 'unlinked'
        if (last['seq'], last['occurred_at']) != (body['seq'], body['occurred_at']):
            return 'stale'
        target = 'running' if start else TARGETS.get(word)
        if target is None:
            return 'no_mapping'                  # decided before any run is read
        bound = [r for r in self.runs if r['routing'] and r['routing']['thread_id'] == thread]
        active = [r for r in bound if r['state'] not in CLOSED]
        if active:
            run = active[-1]
            if run['state'] == 'needs_human':
                return 'awaiting_human'
            if run['state'] == target:
                return 'unchanged'
            self.changed.append((body['kind'], run['state'], target))
            run['state'] = target
            return f'applied_{target}'
        own = [r for r in self.runs if r['harness_kind'] == 't3' and r['external_run_id'] == thread]
        known = [r for r in self.runs if r in bound or r in own]
        previous = known[-1] if known else None  # the newest by creation
        if previous and previous['state'] == target:
            return 'unchanged'
        reopened = previous and previous['state'] in ('succeeded', 'failed') and previous['by_event']
        if not previous or reopened or not own:
            self.created.append(body)
            return 'created'
        return 'execution_thread_closed'         # the thread's own row, closed: refused

    @staticmethod
    def accept(_key, body):
        return 202, {}, {'event_id': body['event_id'], 'forwarded': False, 'reason': 'shadow'}

    def read(self, key, path):
        url = urllib.parse.urlsplit(path)
        query = dict(urllib.parse.parse_qsl(url.query))
        name = url.path.removeprefix(f'/api/orgs/{ORG}/')
        profile = key.removeprefix('sk_test_')
        fields = ('id', 'state', 'routing', 'harness_kind', 'external_run_id')
        if name == 'executions':
            if set(query) != {'active', 'limit', 'offset'} or (query['active'], query['limit']) != ('true', '100'):
                return 400, {}, {'error': 'Invalid agent execution request'}
            mine = [r for r in self.runs if profile in r['owners'] and r['state'] not in CLOSED]
            page = mine[int(query['offset']):][:100]
            return 200, {}, {'executions': [{f: r[f] for f in fields} for r in page], 'total': len(mine)}
        if name.startswith('executions/'):
            for run in self.runs:
                if run['id'] == name.split('/')[1] and profile in run['owners']:
                    return 200, {}, {'execution': {f: run[f] for f in fields}}
            return 404, {}, {}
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
        self.assertEqual((self.atoll.changed, self.atoll.created), ([], []), 'an event changed or created a run')
        sent, last = set(), {}
        for body in (request['body'] for request in self.atoll.requests):
            if body['event_id'] in sent:
                continue
            sent.add(body['event_id'])
            thread, order = body['thread']['id'], (body['seq'], body['occurred_at'])
            self.assertEqual(body.get('status'), 'ended' if body['kind'] == 'turn_ended' else None)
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
        (folder / '.t3-status').write_text('done SECRET-NOTE')
        self.clock.now += 10
        self.update_run('R1', 'completed')
        [end] = self.step(app)
        self.assertEqual(set(end), START_KEYS | {'status'})
        self.assertEqual((end['kind'], end['status']), ('turn_ended', 'ended'))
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

    def test_app_owned_sub_agent_has_a_parent(self):
        folder = self.marked()
        self.thread('C1', folder, parent='T1', relation='subagent')
        app = self.app()
        self.run_('R1', 'C1')
        [start] = self.step(app)
        self.assertEqual(start['thread'], {'id': 'C1', 'parent_id': 'T1'})
        self.assertEqual(set(start), START_KEYS, 'no issue and nothing else')
        self.update_run('R1', 'completed')
        [end] = self.step(app, 2)
        self.assertEqual(end['thread'], start['thread'])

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
        self.clock.now += 2
        self.t3.execute(f"UPDATE {P}subagents SET status = 'completed', completed_at = ? WHERE subagent_id = 'S1'",
                        (self.now(),))
        [end] = self.step(app)
        self.assertEqual((end['kind'], end['thread']['id']), ('turn_ended', 'C1'))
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

    def test_every_way_a_turn_stops_ends_it(self):
        self.marked()
        app = self.app()
        for number, how in enumerate(['interrupted', 'failed', 'cancelled', 'rolled_back', 'deleted']):
            self.run_(f'R{number}')
            self.step(app, 61)
            if how == 'deleted':
                self.t3.execute(f'DELETE FROM {P}runs WHERE run_id = ?', (f'R{number}',))
            else:
                self.update_run(f'R{number}', how)
            [end] = self.step(app, 2)
            self.assertEqual((how, end['kind']), (how, 'turn_ended'))

    def test_run_that_never_executed_is_not_reported(self):
        self.marked()
        app = self.app()
        self.run_('R1', status='queued', started=None, executed=None)
        self.assertEqual(self.step(app), [])
        self.update_run('R1', 'cancelled')
        self.assertEqual(self.step(app, 1), [])
        self.assertEqual(app.store.one("SELECT phase FROM turns")['phase'], 'done')


OPENED = []          # every file the process opens while a test asks for it (an audit hook stays for good)
sys.addaudithook(lambda event, args: OPENED.append(str(args[0])) if event == 'open' and OPENED else None)


class EndWord(World):
    def test_no_status_file_is_read_and_every_end_says_ended(self):
        folder = self.marked()
        app = self.app()
        for number, text in enumerate(('done SECRET-NOTE', 'failed', 'needs_input?', 'milestone')):
            self.run_(f'R{number}')
            self.step(app, 16)
            (folder / '.t3-status').write_text(text)
            (folder / '.atoll-status').write_text(text)
            self.update_run(f'R{number}', 'completed')
            OPENED.append('from here')
            try:
                [end] = self.step(app, 2)
            finally:
                seen = OPENED[:]
                OPENED.clear()
            self.assertEqual(end['status'], 'ended')
            self.assertTrue(any(name.endswith('atoll.json') for name in seen), 'the hook sees opens')
            self.assertEqual([name for name in seen if name.endswith('-status')], [])
        for name in ('.t3-status', '.atoll-status'):
            self.assertNotIn(name, PROGRAM.read_text())

    def test_the_body_builder_has_one_word_for_an_end(self):
        data = {'kind': 'turn_ended', 'thread_id': 'T1', 'parent_id': None, 'at': 0, 'tool': None, 'model': None,
                'turn_id': 'x'}
        for status in ('done', 'done Reported done.', 'failed', 'needs_input', 'waiting', 'idle', '', None):
            self.assertEqual(tr.build_body('e', dict(data, status=status), 'a', True)['status'], 'ended')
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
        self.assertEqual(app.store.all('SELECT * FROM turns') + app.store.all('SELECT * FROM posted'), [])

    def no_posts(self, app, profile):
        for _ in range(tr.RATE):
            app.store.count(profile, 'post', self.clock.now)

    def commit_and_hang_up(self, _key, body):
        self.atoll.record(body)

    def outage_after_a_lost_start(self, close):
        """The start is committed and its answer lost, then 25 hours without Atoll while the turn ends."""
        self.marked(run=False)
        run = self.atoll.register('T1')
        app = self.app()
        self.atoll.respond = self.commit_and_hang_up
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
        self.assertIn(f'model={OPUS} result=would-send', self.log())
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
        self.assertEqual([e['kind'] for e in ends], ['turn_ended'] * 2)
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
        (folder / '.t3-status').write_text('needs_input SECRET-NOTE')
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


class Gated(World):
    def reported(self, thread='T1', **shape):
        """A marked thread with a running run and a reported start. Returns (app, run)."""
        self.marked(thread, run=False)
        run = self.atoll.register(thread, **shape)
        app = self.app()
        self.run_('R1', thread)
        self.assertEqual(len(self.step(app)), 1)
        return app, run

    def held(self, state='waiting', **shape):
        """A turn of T1 whose run is not running. Returns (app, run)."""
        self.marked(run=False)
        run = self.atoll.register('T1', state=state, **shape)
        app = self.app()
        self.run_('R1')
        self.assertEqual(self.step(app), [])
        return app, run

    def finish(self, app, run_id='R1'):
        self.update_run(run_id, 'completed')
        return [e['kind'] for e in self.step(app, 20)]

    def child(self, parent='T1', thread='C1'):
        self.thread(thread, self.root / 'worktrees' / 'T1', parent=parent, relation='subagent')

    def lists(self):
        return sum('executions?' in g['path'] for g in self.atoll.gets)


class Starts(Gated):
    """A start goes only while the thread's own run is running."""

    def test_the_fake_server_has_the_rules(self):
        def send(thread, kind='turn_ended', word='ended'):
            self.clock.now += 1
            now = int(self.clock.now * 1000)
            body = {'event_id': str(uuid.uuid4()), 'kind': kind, 'occurred_at': tr.iso(now), 'seq': now * 1000,
                    'thread': {'id': thread}}
            if kind == 'turn_ended':
                body['status'] = word
            return self.atoll.record(body)

        for state in ('assigned', 'running', 'waiting', 'needs_human', 'succeeded'):
            self.atoll.register(state, state=state)
            self.assertEqual(send(state), 'no_mapping', 'ended touches no run, whatever its state')
        self.assertEqual(send('running', 'turn_started'), 'unchanged')
        self.assertEqual(send('needs_human', 'turn_started'), 'awaiting_human')
        self.assertEqual(send('assigned', 'turn_started'), 'applied_running')
        self.assertEqual(send('waiting', 'turn_started'), 'applied_running')
        self.assertEqual(send('running', word='idle'), 'applied_waiting')
        self.assertEqual(send('succeeded', 'turn_started'), 'execution_thread_closed')
        self.atoll.close_run(self.atoll.register('A'), by_event=True)
        self.assertEqual(send('A', 'turn_started'), 'created')
        self.atoll.close_run(self.atoll.register('B', external=False), 'cancelled')
        self.assertEqual(send('B', 'turn_started'), 'created', 'routing alone is forgotten')
        self.assertEqual(send('unlinked', 'turn_started'), 'unlinked')
        self.assertEqual((len(self.atoll.changed), len(self.atoll.created)), (3, 2))
        self.atoll.changed.clear()
        self.atoll.created.clear()

    def test_only_a_running_run_gets_a_start(self):
        app = self.app()
        for number, state in enumerate(('assigned', 'running', 'waiting', 'needs_human', 'succeeded', 'cancelled')):
            thread = f'T{number}'
            self.marked(thread, run=False)
            self.atoll.register(thread, state=state)
            self.run_(f'R{number}', thread)
            sent = [e['kind'] for e in self.step(app, 61)]
            self.assertEqual((state, sent), (state, ['turn_started'] if state == 'running' else []))
            self.update_run(f'R{number}', 'completed')
            self.step(app, 2)
        for state in ('assigned', 'waiting', 'needs_human'):
            self.assertIn(f'result=hold run-{state}', self.log())
        self.assertIn('result=skip no-run', self.log())

    def test_held_until_the_agent_sets_the_run_to_running(self):
        started = self.now()
        app, run = self.held('assigned')
        for _ in range(4):
            self.assertEqual(self.step(app, 16), [])
        self.assertEqual(self.log().count('result=hold run-assigned'), 1, 'once for each change')
        run['state'] = 'waiting'
        self.assertEqual(self.step(app, 16), [])
        self.assertIn('result=hold run-waiting', self.log())
        run['state'] = 'running'
        [start] = self.step(app, 16)
        self.assertEqual((start['kind'], start['occurred_at']), ('turn_started', started))
        self.assertEqual(start['runtime']['turn_id'], str(uuid.uuid5(tr.NAMESPACE, 'R1')))
        self.assertEqual(self.finish(app), ['turn_ended'])

    def test_no_run_means_no_event_and_a_look_every_15_seconds(self):
        self.marked(run=False)
        app = self.app()
        self.run_('R1')
        looks = []
        for advance in (0, 5, 5, 5, 14, 1):
            self.assertEqual(self.step(app, advance), [])
            looks.append(self.lists())
        self.assertEqual(looks, [1, 1, 1, 2, 2, 3])
        self.assertEqual(self.finish(app), [])
        self.assertEqual(self.step(app, 60), [])
        self.assertEqual((self.atoll.requests, self.outbox(app), self.lists()), ([], [], 4),
                         'one more look at the end, none without an open turn')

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
        self.assertEqual((start['occurred_at'], start['runtime']['model']), (started, SONNET))

    def test_the_run_is_read_by_itself_just_before_the_start(self):
        order = []
        self.atoll.override = lambda _key, path: order.append(path.split(f'{ORG}/')[1].split('?')[0]) or 'default'
        app, run = self.reported()
        self.assertEqual(order, ['executions', f"executions/{run['id']}", f"executions/{run['id']}"])

    def test_a_list_that_still_says_running_does_not_post(self):
        self.marked(run=False)
        run = self.atoll.register('T1')
        self.marked('T2')
        app = self.app()
        self.run_('R2', 'T2')
        self.step(app)                                        # the list is now known for 10 s
        run['state'] = 'waiting'
        self.run_('R1')
        self.assertEqual(self.step(app, 5), [])
        self.assertIn('result=hold run-waiting', self.log())

    def test_a_run_read_older_than_two_seconds_is_not_posted_on(self):
        self.marked()
        app = self.app()
        slow = [True]

        def override(_key, path):
            if 'executions/' in path and slow[0]:
                self.clock.now += 2.5
            return 'default'

        self.atoll.override = override
        self.run_('R1')
        self.assertEqual(self.step(app), [])
        self.assertIn('result=skip stale', self.log())
        slow[0] = False
        self.assertEqual(len(self.step(app, 11)), 1)

    def test_a_run_that_is_no_longer_the_threads_own_gets_no_start(self):
        self.marked()
        app = self.app()
        run = self.atoll.runs[0]
        item = {'id': run['id'], 'state': 'running', 'routing': run['routing'], 'harness_kind': 't3',
                'external_run_id': 'T1'}
        self.run_('R1')
        moved = dict(item, routing={'harness': 't3', 'thread_id': 'T9'})
        for number, detail in enumerate((answer(404), answer(200, {'execution': moved}),
                                         answer(200, {'execution': dict(item, external_run_id='T9')}),
                                         answer(200, {'execution': {}}), answer(500))):
            self.atoll.override = lambda key, path, detail=detail: (
                detail(key, path) if 'executions/' in path else 'default')
            self.assertEqual((number, self.step(app, 16)), (number, []))

    def test_a_failed_or_partial_read_posts_nothing_and_is_tried_again(self):
        self.marked(run=False)
        run = self.atoll.register('T1')
        item = {'id': run['id'], 'state': 'running', 'routing': run['routing'], 'harness_kind': 't3',
                'external_run_id': 'T1'}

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

    def test_another_thread_or_no_routing_or_routing_alone_is_no_run(self):
        self.marked(run=False)
        self.atoll.register('OTHER')
        self.atoll.register('T1', routing=False)
        self.atoll.register('T1', external=False)
        app = self.app()
        self.run_('R1')
        self.assertEqual(self.step(app), [])
        self.assertEqual(self.finish(app), [])

    def test_more_than_a_hundred_active_runs(self):
        self.marked(run=False)
        for number in range(150):
            self.atoll.register(f'X{number}')
        self.atoll.register('T1')
        app = self.app()
        self.run_('R1')
        self.assertEqual(len(self.step(app)), 1)
        self.assertEqual([g['path'].rsplit('=', 1)[1] for g in self.atoll.gets if 'offset=' in g['path']],
                         ['0', '100'])

    def test_a_start_dropped_while_waiting_comes_again_when_running(self):
        self.marked(run=False)
        run = self.atoll.register('T1')
        app = self.app()
        self.atoll.respond = answer(503)
        self.run_('R1')
        [first] = self.step(app)
        self.atoll.respond = Atoll.accept
        run['state'] = 'waiting'
        self.assertEqual(self.step(app, 60), [])
        self.assertEqual(self.outbox(app), [])
        run['state'] = 'running'
        [again] = self.step(app, 16)
        self.assertEqual((again['kind'], again['runtime']['turn_id']), ('turn_started', first['runtime']['turn_id']))
        self.assertGreater(again['seq'], first['seq'])


class ModelChanges(Gated):
    def test_a_change_while_the_run_is_not_running_is_left_to_the_end(self):
        app, run = self.reported()
        run['state'] = 'waiting'
        self.provider_turn('R1:a1', SONNET)
        self.assertEqual(self.step(app, 11), [])
        self.assertEqual(self.outbox(app), [])
        run['state'] = 'running'
        self.assertEqual(self.step(app, 30), [], 'the change is not brought up again')
        self.update_run('R1', 'completed')
        [end] = self.step(app, 2)
        self.assertEqual((end['kind'], end['runtime']['model']), ('turn_ended', SONNET))

    def test_a_change_while_running_is_posted(self):
        app, _ = self.reported()
        self.provider_turn('R1:a1', SONNET)
        [change] = self.step(app, 11)
        self.assertEqual((change['kind'], change['runtime']['model']), ('turn_started', SONNET))


class Ends(Gated):
    """An end says `ended`: it can change no run and create none, so no run is asked about."""

    def test_the_end_of_a_posted_start_needs_no_read(self):
        app, _ = self.reported()
        looks = len(self.atoll.gets)
        self.atoll.override = answer(500)
        self.assertEqual(self.finish(app), ['turn_ended'])
        self.assertEqual(len(self.atoll.gets), looks)

    def test_the_end_goes_once_after_the_run_was_closed(self):
        app = self.app()
        cases = [('succeeded', False, {}), ('failed', False, {}), ('cancelled', False, {}),
                 ('succeeded', True, {}), ('failed', True, {}), ('cancelled', False, {'newer': True})]
        for number, (state, by_event, more) in enumerate(cases):
            thread = f'T{number}'
            self.marked(thread, run=False)
            run = self.atoll.register(thread)
            self.run_(f'R{number}', thread)
            self.assertEqual(len(self.step(app, 16)), 1)
            self.atoll.close_run(run, state, by_event)
            if more:
                self.atoll.register(thread, external=False)
            self.assertEqual(self.finish(app, f'R{number}'), ['turn_ended'])
            self.assertEqual(self.step(app, 1000), [])
        self.assertEqual(self.outbox(app), [])

    def test_never_running_gives_one_end_with_the_tool_and_model(self):
        for number, state in enumerate(('assigned', 'waiting', 'needs_human')):
            thread = f'T{number}'
            self.marked(thread, run=False)
            self.atoll.register(thread, state=state)
            app = self.app()
            self.run_(f'R{number}', thread)
            self.step(app)
            self.update_run(f'R{number}', 'completed')
            [end] = self.step(app, 5)
            self.assertEqual((end['kind'], end['thread']['id'], end['runtime']['tool'], end['runtime']['model']),
                             ('turn_ended', thread, 'claude-code', OPUS))
            self.assertEqual(self.step(app, 1000), [])

    def test_a_run_registered_just_before_the_end_gets_the_end_only(self):
        self.marked(run=False)
        app = self.app()
        self.run_('R1')
        self.step(app)
        self.atoll.register('T1')
        self.assertEqual(self.finish(app), ['turn_ended'])

    def test_a_run_closed_before_the_end_of_a_held_turn_gets_nothing(self):
        app, run = self.held()
        self.atoll.close_run(run)
        self.assertEqual(self.finish(app), [])
        self.assertEqual(self.outbox(app), [])

    def test_an_end_alone_is_kept_while_atoll_cannot_be_asked(self):
        app, _ = self.held()
        self.atoll.override = answer(500)
        self.assertEqual(self.finish(app), [])
        self.assertEqual(len(self.outbox(app)), 1)
        self.atoll.override = lambda _key, _path: 'default'
        self.assertEqual([e['kind'] for e in self.step(app, 11)], ['turn_ended'])

    def test_an_end_alone_expires_like_anything_never_posted(self):
        app, _ = self.held()
        self.atoll.override = answer(500)
        self.finish(app)
        self.clock.now += tr.UNSTARTED_TTL + 1
        app.tracker.maintain()
        self.assertEqual(self.outbox(app), [])

    def test_off_with_a_held_turn_says_nothing_and_on_starts_it_when_running(self):
        started = self.now()
        app, run = self.held()
        self.assertEqual(app.close_open(limit=1), (0, 0))
        self.assertEqual(self.atoll.requests, [])
        app = self.restart(app)
        self.assertEqual(self.step(app, 20), [])
        run['state'] = 'running'
        [start] = self.step(app, 20)
        self.assertEqual((start['kind'], start['occurred_at']), ('turn_started', started))

    def test_off_with_a_start_not_taken_yet_says_nothing_once_the_run_is_not_running(self):
        self.marked(run=False)
        run = self.atoll.register('T1')
        app = self.app()
        self.atoll.respond = answer(401)
        self.run_('R1')
        self.assertEqual(len(self.step(app)), 1)
        run['state'] = 'waiting'
        self.clock.now += 901
        self.atoll.respond = Atoll.accept
        self.assertEqual(app.close_open(limit=1), (1, 0))
        self.assertEqual([r['body']['kind'] for r in self.atoll.requests], ['turn_started'], 'only the refused try')

    # -- posted, but no answer -------------------------------------------------------------------

    def commit_and_hang_up(self, _key, body):
        self.atoll.record(body)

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

    def test_lost_answer_then_closed_run_gives_one_end(self):
        app = self.lost_start(self.commit_and_hang_up)
        self.assertEqual([e['kind'] for e in self.step(app, 20)], ['turn_ended'])
        self.assertEqual(self.step(app, 1000), [])
        self.assertEqual(self.outbox(app), [])

    def test_lost_answer_then_restart_gives_one_end(self):
        app = self.restart(self.lost_start(self.commit_and_hang_up))
        self.assertEqual([e['kind'] for e in self.step(app, 20)], ['turn_ended'])

    def test_a_start_that_got_no_answer_gets_its_end_even_if_it_never_arrived(self):
        app = self.lost_start(lambda _key, _body: None)
        self.assertEqual([e['kind'] for e in self.step(app, 20)], ['turn_ended'])

    def test_a_refused_start_is_no_start(self):
        for number, status in enumerate((400, 404, 409)):
            thread = f'T{number}'
            self.marked(thread, run=False)
            run = self.atoll.register(thread)
            app = self.app()
            self.atoll.respond = answer(status, {'code': 'EXECUTION_THREAD_CLOSED'} if status == 409 else None)
            self.run_(f'R{number}', thread)
            self.assertEqual(len(self.step(app, 11)), 1)
            self.assertEqual(app.store.all('SELECT * FROM posted'), [])
            self.atoll.respond = Atoll.accept
            self.atoll.close_run(run, 'cancelled')
            self.update_run(f'R{number}', 'completed')
            self.assertEqual(self.step(app, 20), [])

    def test_no_answer_and_then_a_refusal_still_counts_as_posted(self):
        self.marked()
        app = self.app()
        self.atoll.respond = lambda _key, _body: None
        self.run_('R1')
        self.step(app)
        self.atoll.respond = answer(401)
        self.step(app, 301)
        [row] = app.store.all('SELECT accepted, unanswered FROM posted')
        self.assertEqual(row, {'accepted': 0, 'unanswered': 1})
        self.update_run('R1', 'completed')
        self.atoll.respond = Atoll.accept
        self.assertEqual([e['kind'] for e in self.step(app, 901)][-1], 'turn_ended')

    def test_a_crash_between_post_and_answer_is_remembered(self):
        def crash(*_args):
            raise OSError('stopped here')

        self.marked(run=False)
        run = self.atoll.register('T1')
        app = self.app()
        app.sender.settle = crash
        self.run_('R1')
        with self.assertRaises(OSError):
            self.step(app)
        app = self.restart(app)
        self.atoll.close_run(run, 'cancelled')
        self.assertEqual(self.finish(app), ['turn_ended'])

    def test_503_on_an_end_is_sent_again_with_the_same_id(self):
        app, run = self.reported()
        self.atoll.close_run(run, 'cancelled')
        self.atoll.respond = answer(503)
        self.assertEqual(self.finish(app), ['turn_ended'])
        self.atoll.respond = Atoll.accept
        self.assertEqual([e['kind'] for e in self.step(app, 20)], ['turn_ended'])
        self.assertEqual(self.atoll.requests[-1]['body']['event_id'], self.atoll.requests[-2]['body']['event_id'])

    def test_400_naming_runtime_on_an_end_alone(self):
        app, _ = self.held()
        self.atoll.respond = lambda key, body: (
            (400, {}, {'error': 'Invalid agent event: runtime', 'code': 'INVALID_AGENT_EVENT'})
            if 'runtime' in body else Atoll.accept(key, body))
        self.update_run('R1', 'completed')
        first, second = self.step(app, 5)
        self.assertEqual((first['event_id'], 'runtime' in second), (second['event_id'], False))
        self.assertEqual(self.outbox(app), [])

    def test_a_replay_after_downtime_asks_for_starts_not_for_ends(self):
        self.marked('T1', run=False)
        self.marked('T2', run=False)
        never, posted = self.atoll.register('T1'), self.atoll.register('T2')
        app = self.app()
        self.run_('R2', 'T2')
        self.step(app)
        self.atoll.override = self.atoll.respond = answer(503)
        self.run_('R1', 'T1')
        self.update_run('R2', 'completed')
        self.step(app)
        app.close()
        self.apps.remove(app)
        self.atoll.override, self.atoll.respond = lambda _key, _path: 'default', Atoll.accept
        never['state'] = posted['state'] = 'waiting'
        app = self.app()
        self.assertEqual([(e['thread']['id'], e['kind']) for e in self.step(app, 600)], [('T2', 'turn_ended')])


class SubAgents(Gated):
    """A sub-agent without a task link: its events are unlinked in Atoll and touch no run."""

    def test_without_an_active_ancestor_run_nothing_is_sent(self):
        self.marked(run=False)
        self.child()
        app = self.app()
        self.run_('R1', 'C1')
        self.assertEqual(self.step(app), [])
        self.assertEqual(self.finish(app), [])

    def test_under_an_ancestor_run_in_any_state_and_of_any_kind(self):
        for number, (state, external) in enumerate((('waiting', True), ('assigned', True), ('running', False))):
            parent, child = f'P{number}', f'C{number}'
            self.marked(parent, run=False)
            self.atoll.register(parent, state=state, external=external)
            self.thread(child, self.root / 'worktrees' / parent, parent=parent, relation='subagent')
            app = self.app()
            self.run_(f'R{number}', child)
            [start] = self.step(app, 11)
            self.assertEqual(start['thread'], {'id': child, 'parent_id': parent})
            self.assertEqual(self.finish(app, f'R{number}'), ['turn_ended'])

    def test_a_grandparent_counts_and_the_end_needs_no_link_check(self):
        self.marked(run=False)
        run = self.atoll.register('T1')
        self.child(thread='M1')
        self.child(parent='M1')
        app = self.app()
        self.run_('R1', 'C1')
        [start] = self.step(app)
        self.assertEqual(start['thread'], {'id': 'C1', 'parent_id': 'M1'})
        self.atoll.close_run(run, by_event=True)
        looks = len(self.atoll.gets)
        self.assertEqual(self.finish(app), ['turn_ended'])
        self.assertEqual(len(self.atoll.gets), looks)

    def test_with_its_own_task_link_it_needs_its_own_running_run(self):
        self.marked()
        self.child()
        self.atoll.links['C1'] = 'another-issue'
        app = self.app()
        self.run_('R1', 'C1')
        self.assertEqual(self.step(app), [])
        own = self.atoll.register('C1', state='assigned')
        self.assertEqual(self.step(app, 16), [])
        self.assertIn('result=hold run-assigned', self.log())
        own['state'] = 'running'
        [start] = self.step(app, 16)
        self.assertEqual(start['thread'], {'id': 'C1', 'parent_id': 'T1'})

    def test_the_link_is_read_last_before_every_start(self):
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
        # One look for the run, then before each start its own read of the link; the end reads nothing.
        self.assertEqual(order, ['runs', 'link', 'link', 'turn_started', 'link', 'turn_started', 'turn_ended'])

    def test_a_link_answer_older_than_two_seconds_is_not_posted_on(self):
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

    def test_a_list_of_runs_older_than_ten_seconds_is_read_again(self):
        self.marked(run=False)
        self.atoll.register('T1')
        self.child()
        app = self.app()
        reads = []

        def slow_link(_key, path):
            if 'thread_id=' in path:
                reads.append(path)
                if len(reads) == 2:                # the send's own read: the list is now too old
                    self.clock.now += 11
            return 'default'

        self.atoll.override = slow_link
        self.run_('R1', 'C1')
        self.assertEqual(self.step(app), [])
        self.assertEqual(len(self.step(app, 11)), 1)
        self.assertEqual(self.lists(), 2)

    def test_linked_before_the_start_goes_out_it_gets_nothing(self):
        self.marked(run=False)
        self.atoll.register('T1')
        self.child()
        app = self.app()
        self.atoll.links['C1'] = 'linked-by-hand'
        self.run_('R1', 'C1')
        self.assertEqual(self.step(app), [])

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


class RemainingRace(Gated):
    """The known limit: what happens in the moment between our last read and the moment Atoll has a start
    cannot be prevented from this side. Each test shows what then happens."""

    def in_between(self, change):
        def respond(key, body):
            change()
            return Atoll.accept(key, body)
        self.atoll.respond = respond

    def test_the_agent_sets_waiting_between_the_read_and_the_post_and_our_start_moves_it_back_to_running(self):
        self.marked(run=False)
        run = self.atoll.register('T1')
        app = self.app()
        self.in_between(lambda: run.update(state='waiting'))
        self.run_('R1')
        self.assertEqual(len(self.step(app)), 1)
        self.assertEqual((run['state'], self.atoll.changed), ('running', [('turn_started', 'waiting', 'running')]))
        self.atoll.changed.clear()

    def test_another_program_closes_the_run_in_that_moment_and_our_start_makes_a_new_run(self):
        self.marked(run=False)
        run = self.atoll.register('T1')
        app = self.app()
        self.in_between(lambda: self.atoll.close_run(run, by_event=True))
        self.run_('R1')
        self.step(app)
        self.assertEqual(len(self.atoll.created), 1)
        self.atoll.created.clear()

    def test_a_person_links_a_sub_agent_in_that_moment_and_our_start_makes_a_run(self):
        self.marked(run=False)
        self.atoll.register('T1')
        self.child()
        app = self.app()
        self.in_between(lambda: self.atoll.links.update(C1='linked-by-hand'))
        self.run_('R1', 'C1')
        self.step(app)
        self.assertEqual(len(self.atoll.created), 1)
        self.atoll.created.clear()

    def test_the_agent_closing_its_run_in_that_moment_is_harmless(self):
        for state in ('succeeded', 'failed', 'cancelled'):
            thread = state
            self.marked(thread, run=False)
            run = self.atoll.register(thread)
            app = self.app()
            self.in_between(lambda: self.atoll.close_run(run, state))
            self.run_(thread, thread)
            self.assertEqual(len(self.step(app, 11)), 1)
            self.update_run(thread, 'completed')
            self.step(app, 11)


# The state file of the version before this one: its schema, as it was.
OLD_STATE = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS turns (
  key TEXT PRIMARY KEY, source TEXT NOT NULL, ref TEXT NOT NULL, thread_id TEXT NOT NULL, parent_id TEXT,
  ancestors TEXT, bot TEXT, phase TEXT NOT NULL DEFAULT 'new', live INTEGER NOT NULL DEFAULT 0,
  cycle INTEGER NOT NULL DEFAULT 0, tool TEXT, model TEXT, n INTEGER NOT NULL DEFAULT 0, start_ms INTEGER,
  found REAL NOT NULL, look_at REAL, wait REAL, done_at REAL, check_at REAL, decision TEXT);
CREATE INDEX IF NOT EXISTS turns_phase ON turns(phase);
CREATE TABLE IF NOT EXISTS threads (
  thread_id TEXT PRIMARY KEY, last_ms INTEGER NOT NULL DEFAULT 0, owner TEXT,
  refused_until REAL NOT NULL DEFAULT 0, used REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, turn_key TEXT NOT NULL, bot TEXT NOT NULL,
  event_id TEXT NOT NULL, data TEXT NOT NULL, created REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
  next_at REAL NOT NULL DEFAULT 0, refused TEXT NOT NULL DEFAULT '', no_runtime INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS outbox_thread ON outbox(thread_id, id);
CREATE INDEX IF NOT EXISTS outbox_turn ON outbox(turn_key);
-- A start that was posted. cycle: `off` then `on` starts a turn a second time. since: the turn's start, or the first
-- POST when that is earlier. ids: the turn_started events posted for it.
CREATE TABLE IF NOT EXISTS starts (
  id TEXT PRIMARY KEY, turn_key TEXT NOT NULL, accepted INTEGER NOT NULL, run_id TEXT, profile TEXT,
  since REAL NOT NULL, ids TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sends (profile TEXT NOT NULL, kind TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS pauses (profile TEXT PRIMARY KEY, until REAL NOT NULL);
"""


class Upgrade(Gated):
    def status(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            tr.status(tr.Paths({'HOME': str(self.state), 'GROKBOT_TURN_DIR': str(self.state)}))
        return out.getvalue()

    def test_a_state_file_of_the_version_before(self):
        """T1: a turn with an accepted start, still running. T2: a turn that ended, its start without an answer
        and its end, with a status word, still queued."""
        self.marked('T1', run=False)
        self.marked('T2', run=False)
        db = sqlite3.connect(self.state / 'state.sqlite', isolation_level=None)
        db.execute('PRAGMA journal_mode=WAL')                  # as the program leaves it
        db.executescript(OLD_STATE)
        now = self.clock.now
        self.run_('R1', 'T1')
        self.run_('R2', 'T2', status='completed')
        for key, thread, phase, accepted in (('R1', 'T1', 'open', 1), ('R2', 'T2', 'done', 0)):
            db.execute("INSERT INTO turns(key, source, ref, thread_id, ancestors, bot, phase, live, tool, model, n, "
                       "start_ms, found, done_at) VALUES (?, 'run', ?, ?, '[]', 'grokky', ?, 1, 'claude-code', ?, 1, "
                       "?, ?, ?)", (key, key, thread, phase, OPUS, int(now * 1000), now, now if phase == 'done' else None))
            db.execute('INSERT INTO threads(thread_id, last_ms, used) VALUES (?, ?, ?)',
                       (thread, int(now * 1000) + 5, now))
            db.execute('INSERT INTO starts VALUES (?, ?, ?, ?, ?, ?, ?)',
                       (f'{key}#0', key, accepted, 'run', 'grokky', now, '[]'))
        old = {'kind': 'turn_ended', 'thread_id': 'T2', 'parent_id': None, 'status': 'milestone', 'start': 'R2#0',
               'at': int(now * 1000) + 5, 'tool': 'claude-code', 'model': OPUS, 'live': True, 'ancestors': [],
               'turn_id': str(uuid.uuid4())}
        db.execute("INSERT INTO outbox(thread_id, turn_key, bot, event_id, data, created) VALUES "
                   "('T2', 'R2', 'grokky', ?, ?, ?)", (str(uuid.uuid4()), json.dumps(old), now))
        db.close()
        before = self.status()                                 # `on` asks at once, the service may not be up yet
        self.assertRegex(before, r'open turns:  1\n')
        self.assertRegex(before, r'outbox:      1\n')
        # The service moves the table between two reads of status: status still sees one state of the file.
        apps, connect = [], sqlite3.connect

        class Moved(sqlite3.Connection):
            def execute(db, sql, *args):
                if 'FROM turns' in sql and not apps:
                    apps.append(None)
                    sqlite3.connect = connect
                    apps[0] = self.app()
                return super().execute(sql, *args)

        sqlite3.connect = lambda *args, **kwargs: connect(*args, factory=Moved, **kwargs)
        self.addCleanup(setattr, sqlite3, 'connect', connect)
        self.assertEqual(self.status(), before)
        [app] = apps
        self.assertEqual(self.status(), before)
        [queued] = self.step(app)
        self.assertEqual((queued['thread']['id'], queued['status']), ('T2', 'ended'))
        self.update_run('R1', 'completed')
        [end] = self.step(app, 5)
        self.assertEqual((end['thread']['id'], end['status']), ('T1', 'ended'))
        self.assertEqual(self.atoll.gets, [], 'ends of posted starts need no read')
        self.assertEqual(app.store.all("SELECT name FROM sqlite_master WHERE name = 'starts'"), [])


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
