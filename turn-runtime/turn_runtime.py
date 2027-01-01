#!/usr/bin/env python3
"""Report the tool and model of each T3 turn to Atoll (docs/turn-runtime.md).

Reads T3's run records read-only and posts turn_started / turn_ended events. It shares nothing
with the hooks except marker files and a read of the thread registry. Standard library only.

Four parts: Tracker (T3 -> turns, events in a local outbox), Gate (does Atoll have a run for the
thread?), Sender (outbox -> Atoll) and a small command line. The Tracker never waits for the network.

The gate is the important rule: a turn event for a thread that is linked to a task and has no run
makes Atoll create one, which blocks the task. So nothing is sent unless Atoll is known not to.
"""
import argparse
import email.utils
import fcntl
import hashlib
import http.client
import json
import logging
import logging.handlers
import os
import random
import re
import signal
import sqlite3
import stat
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

P = 'orchestration_v2_projection_'
ACTIVE = ('queued', 'preparing', 'starting', 'running', 'waiting')
TERMINAL = ('completed', 'failed', 'cancelled', 'interrupted', 'rolled_back')
# The only words a turn_ended may carry. Anything else could finish the run in Atoll, which can
# make its task due for a heartbeat and wake a bot. The agent closes its own run.
STATUSES = ('waiting', 'milestone', 'idle')
RUN_STATES = ('assigned', 'running', 'waiting', 'needs_human')
CLOSED_STATES = ('succeeded', 'failed', 'cancelled')
TOOLS = {'claudeAgent': 'claude-code', 'githubCopilot': 'github-copilot'}
EFFORT_SUFFIXES = ('-low', '-medium', '-high', '-xhigh', '-max')
NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, 'grokbot-t3-bridge/turn-runtime')
DEFAULT_BASE = 'https://atollhq.com'

DRIVER_WAIT = 3          # seconds to wait for a driver before starting without runtime
MARKER_FAST = 120        # seconds a missing marker is looked for on every poll
MARKER_SLOW = 30         # seconds between looks after that
REMEMBER = 7 * 86400     # finished turns, so that none is reported twice
THREAD_MEMORY = 30 * 86400
OUTBOX_MAX = 5000
UNSTARTED_TTL = 24 * 3600
ACCEPTED_TTL = 7 * 86400
BACKOFF_MIN, BACKOFF_MAX = 2, 300
PAUSE_401 = 900
# Atoll allows 60 writes a minute per key, shared with the bot's own CLI.
RATE, RATE_WINDOW = 20, 60
REFUSED_FOR = 6 * 3600
TIMEOUT = 5
WORKERS = 4
RUN_CHECK = 15           # seconds between looks for the run of a turn that has none
SNAPSHOT_AGE = 10        # what is read from Atoll counts this long before a send
LINK_AGE = 2             # "this sub-agent has no task link" counts only this long
REPORT_LIMIT, REPORT_PAGES = 999, 10   # Atoll's event report; longer counts as unknown
CLOCK_MARGIN = 300       # the report is read from this long before our start was posted
READ_RATE = 30           # reads a minute per profile
PAGES = 20               # of 100 active runs: more than that counts as unknown
READ_MAX = 4 << 20
ANCESTORS = 5

# Of an outbox row (o): was a start of its turn ever posted? Then Atoll has it, or may have.
HELD = "EXISTS (SELECT 1 FROM starts WHERE id = json_extract(o.data, '$.start'))"


def field(path):
    """SQL for one payload field; a broken payload reads as NULL instead of failing the poll."""
    return f"CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.{path}') END"


# Every query on T3's database goes through an index or the rowid: the file is large and live.
RUN_SELECT = (f"SELECT run_id, thread_id, status, completed_at, provider_instance_id AS instance, "
              f"{field('startedAt')} AS started, {field('completedAt')} AS payload_completed, "
              f"{field('modelSelection.model')} AS selected, {field('activeAttemptId')} AS attempt FROM {P}runs")
SQL = {
    'active': f"{RUN_SELECT} INDEXED BY {P}runs_recovery_idx "
              f"WHERE status IN ('queued', 'preparing', 'starting', 'running', 'waiting')",
    'run': f'{RUN_SELECT} WHERE run_id = ?',
    'turns': f"SELECT {field('model')} AS model, {field('nativeTurnRef.driver')} AS driver "
             f'FROM {P}provider_turns WHERE run_attempt_id = ? ORDER BY rowid',
    'driver': f'SELECT driver FROM {P}provider_sessions WHERE provider_instance_id = ? AND driver IS NOT NULL LIMIT 1',
    'thread': f"SELECT project_id, {field('worktreePath')} AS worktree, "
              f"{field('lineage.parentThreadId')} AS parent, {field('lineage.relationshipToParent')} AS relation "
              f'FROM {P}threads WHERE thread_id = ?',
    'natives': f'SELECT subagent_id FROM {P}subagents WHERE thread_id = ? AND started_at >= ? '
               f"AND origin = 'provider_native' AND child_thread_id IS NOT NULL",
    'native': f'SELECT subagent_id, thread_id AS parent, child_thread_id AS thread_id, status, '
              f'started_at AS started, completed_at, driver, provider_instance_id AS instance, '
              f"{field('model')} AS selected, {field('driver')} AS payload_driver "
              f'FROM {P}subagents WHERE subagent_id = ?',
    'project': 'SELECT workspace_root FROM projection_projects WHERE project_id = ?',
}

SCHEMA = '''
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
'''


# ---- small helpers -------------------------------------------------------------------------------

def parse_ms(text):
    """T3's ISO time as epoch milliseconds, or None."""
    try:
        when = datetime.fromisoformat(text)
        return int(when.replace(tzinfo=when.tzinfo or timezone.utc).timestamp() * 1000)
    except (TypeError, ValueError, OverflowError):
        return None


def iso(ms):
    when = datetime.fromtimestamp(ms // 1000, timezone.utc)
    return f'{when:%Y-%m-%dT%H:%M:%S}.{ms % 1000:03d}Z'


def read_small(path, limit):
    """The start of a regular file and its mtime, or (None, None). Never blocks on a pipe."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except (OSError, ValueError):
        return None, None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None, None
        return os.read(fd, limit).decode('utf-8', 'replace'), info.st_mtime
    except OSError:
        return None, None
    finally:
        os.close(fd)


def read_json(path):
    try:
        with open(path, 'rb') as handle:
            value = json.loads(handle.read(1 << 20))
    except (OSError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def event_id(turn_key, number):
    return str(uuid.uuid5(NAMESPACE, f'{turn_key}\n{number}'))


def start_id(turn):
    return f"{turn['key']}#{turn['cycle']}"


def text_of(value):
    return value if isinstance(value, str) and value else None


def valid_thread(value):
    return bool(text_of(value)) and len(value) <= 255 and not any(c.isspace() for c in value)


def bot_name(raw):
    return re.sub(r'[^a-z0-9_-]', '', raw or '')


def marker_bot(folder):
    """The bot a folder is marked for, like notify.sh: .t3-callback, then the .atoll marker."""
    if not text_of(folder) or not os.path.isabs(folder):
        return ''
    root = Path(folder)
    text, _ = read_small(root / '.t3-callback', 256)
    if text is not None:
        return bot_name(text.split('\n', 1)[0])
    marker = root / '.atoll'
    if marker.is_dir():
        marker = marker / 'marker.json'
    text, _ = read_small(marker, 4096)
    try:
        agent = json.loads(text or '').get('agent')
    except (ValueError, AttributeError, RecursionError):
        return ''
    return bot_name(agent.split('\n', 1)[0]) if isinstance(agent, str) else ''


class Paths:
    def __init__(self, env=os.environ):
        home = Path(env.get('HOME') or Path.home())
        self.state = Path(env.get('GROKBOT_TURN_DIR') or home / '.grokbot-hooks' / 'turn-runtime')
        t3_home = Path(env.get('T3CODE_HOME') or home / '.t3')
        self.t3 = Path(env.get('GROKBOT_T3_DB') or t3_home / 'userdata' / 'statev2.sqlite')
        self.registry = Path(env.get('GROKBOT_REGISTRY_DB') or home / '.grokbot-hooks' / 'threads.sqlite')
        self.atoll = Path(env.get('GROKBOT_ATOLL_CONFIG') or home / '.atoll' / 'config.json')


class Log:
    """One short line per event. Callers pass fixed words, ids and codes: never paths, text or keys."""

    def __init__(self, path):
        self.handler = logging.handlers.RotatingFileHandler(path, maxBytes=1_000_000, backupCount=2, delay=True)

    def __call__(self, line):
        stamp = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        clean = ''.join(c if c.isprintable() else '?' for c in line)[:600]
        self.handler.handle(logging.makeLogRecord({'msg': f'{stamp} {clean}'}))

    def event(self, bot, data, result):
        short = hashlib.sha256(data['thread_id'].encode()).hexdigest()[:8]
        self(f"bot={bot} kind={data['kind']} thread={short} tool={data.get('tool') or '-'} "
             f"model={data.get('model') or '-'} status={data.get('status') or '-'} result={result}")


class Config:
    """config.json, read again when it changes. Without a readable one, nothing is reported."""
    INERT = {'mode': 'dry-run', 'only_bots': [], 'allowed_orgs': [], 'bots': {}, 'poll_seconds': 1}

    def __init__(self, path, log):
        self.path, self.log = path, log
        self.data, self.signature, self.error = dict(self.INERT), object(), None
        self.generation = 0      # counts changes; sender threads load the file too
        self.lock = threading.Lock()

    def load(self):
        """Reads the file again when it changed."""
        with self.lock:
            try:
                info = os.stat(self.path)
                signature = (info.st_mtime_ns, info.st_size, info.st_ino)
            except OSError:
                signature = None
            if signature == self.signature:
                return
            self.signature = signature
            data = self.parse(read_json(self.path))
            if data:
                self.data, self.error = data, None
            else:
                self.error = 'config unreadable or invalid'
                self.log('config-error unreadable or invalid, keeping the last good one')
            self.generation += 1

    def parse(self, raw):
        if raw is None:
            return None
        only = raw.get('only_bots', [])
        orgs = raw.get('allowed_orgs', [])
        bots = raw.get('bots', {})
        poll = raw.get('poll_seconds', 1)
        if not (only == '*' or isinstance(only, list)) or not isinstance(orgs, list) \
                or not isinstance(bots, dict) or not isinstance(poll, (int, float)):
            return None
        return {'mode': 'live' if raw.get('mode') == 'live' else 'dry-run', 'only_bots': only,
                'allowed_orgs': [o for o in orgs if isinstance(o, str)], 'bots': bots,
                'poll_seconds': min(max(0.2, poll), 60)}

    @property
    def live(self):
        return self.data['mode'] == 'live'

    def wanted(self, bot):
        only = self.data['only_bots']
        return bool(bot) and bot in self.data['bots'] and (only == '*' or bot in only)


def base_url(raw):
    """https only, except on loopback (tests, a local Atoll)."""
    base = (raw or DEFAULT_BASE).rstrip('/')
    try:
        parts = urllib.parse.urlsplit(base)
        host = parts.hostname
    except ValueError:
        return None
    loopback = host in ('127.0.0.1', '::1', 'localhost')
    return base if host and (parts.scheme == 'https' or parts.scheme == 'http' and loopback) else None


def candidates(paths, config, bot):
    """The profiles that may report for a bot, in config order. None: Atoll's config is unreadable.
    Read again on every call, so that no key is held longer than one send."""
    entries = config.data['bots'].get(bot)
    if not isinstance(entries, list):
        return []
    atoll = read_json(paths.atoll)
    if atoll is None or not isinstance(atoll.get('profiles'), dict):
        return None
    found = []
    for entry in entries:
        name = text_of(entry.get('profile')) if isinstance(entry, dict) else None
        profile = atoll['profiles'].get(name) if name else None
        if not isinstance(profile, dict) or profile.get('orgId') not in config.data['allowed_orgs']:
            continue
        base = base_url(text_of(profile.get('baseUrl')))
        if not base:
            continue
        alias = text_of(entry.get('alias')) or ('ranky' if bot == 'ranky' else name)
        if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', alias):
            continue
        key = text_of(profile.get('apiKey'))
        if key and not re.fullmatch(r'[\x21-\x7e]+', key):
            key = None
        found.append({'profile': name, 'alias': alias, 'org': profile['orgId'], 'base': base, 'key': key})
    return found


class Store:
    """state.sqlite. One connection, shared under a lock; tx() makes a change and its event atomic."""

    def __init__(self, path):
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, timeout=5, isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        os.chmod(path, 0o600)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript(SCHEMA)

    @contextmanager
    def tx(self):
        with self.lock:
            self.db.execute('BEGIN IMMEDIATE')
            try:
                yield self
                self.db.execute('COMMIT')
            except BaseException:
                self.db.execute('ROLLBACK')
                raise

    def all(self, sql, *args):
        with self.lock:
            return [dict(row) for row in self.db.execute(sql, args).fetchall()]

    def one(self, sql, *args):
        rows = self.all(sql, *args)
        return rows[0] if rows else None

    def run(self, sql, *args):
        with self.lock:
            return self.db.execute(sql, args).rowcount

    def meta(self, key):
        row = self.one('SELECT v FROM meta WHERE k = ?', key)
        return row['v'] if row else None

    def set_meta(self, key, value):
        self.run('INSERT OR REPLACE INTO meta VALUES (?, ?)', key, str(value))

    def error(self, text):
        self.set_meta('last_error', f'{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ} {text}')

    def thread(self, thread_id, now):
        self.run('INSERT OR IGNORE INTO threads(thread_id) VALUES (?)', thread_id)
        self.run('UPDATE threads SET used = ? WHERE thread_id = ?', now, thread_id)
        return self.one('SELECT * FROM threads WHERE thread_id = ?', thread_id)

    def add_turn(self, key, source, ref, thread_id, now):
        self.run('INSERT OR IGNORE INTO turns(key, source, ref, thread_id, found, look_at) VALUES (?,?,?,?,?,?)',
                 key, source, ref, thread_id, now, now)

    def save(self, turn):
        columns = [c for c in turn if c != 'key']
        self.run(f"UPDATE turns SET {', '.join(c + ' = ?' for c in columns)} WHERE key = ?",
                 *[turn[c] for c in columns], turn['key'])

    def start_of(self, start):
        """The record of a start that was posted, or None."""
        row = self.one('SELECT * FROM starts WHERE id = ?', start)
        return row and dict(row, ids=json.loads(row['ids']))

    def queue(self, log, turn, kind, at, now, status=None):
        """Puts one event of a turn in the outbox. Returns the time it carries. Call inside tx()."""
        thread = self.thread(turn['thread_id'], now)
        at = max(at, thread['last_ms'] + 1)          # strictly increasing per thread
        self.run('UPDATE threads SET last_ms = ? WHERE thread_id = ?', at, turn['thread_id'])
        turn['n'] += 1
        data = {'kind': kind, 'thread_id': turn['thread_id'], 'parent_id': turn['parent_id'], 'status': status,
                'start': start_id(turn),
                'at': at, 'tool': turn['tool'], 'model': turn['model'], 'live': bool(turn['live']),
                'ancestors': json.loads(turn['ancestors'] or '[]'),
                'turn_id': str(uuid.uuid5(NAMESPACE, turn['key']))}
        if thread['refused_until'] > now:
            log.event(turn['bot'], data, 'not-sent-refused')
            return at
        self.run('INSERT INTO outbox(thread_id, turn_key, bot, event_id, data, created) VALUES (?,?,?,?,?,?)',
                 turn['thread_id'], turn['key'], turn['bot'],
                 event_id(turn['key'], turn['n']), json.dumps(data), now)
        # Bounded: whole turns go, those whose start Atoll cannot have first.
        while self.one('SELECT count(*) AS n FROM outbox')['n'] > OUTBOX_MAX:
            victim = self.one(f'SELECT turn_key AS key FROM outbox o ORDER BY {HELD}, id LIMIT 1')
            self.run('DELETE FROM outbox WHERE turn_key = ?', victim['key'])
            log('outbox full, dropped the events of one turn')
        return at

    # Limits and pauses are on disk, so that a restart or `off` respects them.

    def paused_until(self, profile, now):
        row = self.one('SELECT until FROM pauses WHERE profile = ? AND until > ?', profile, now)
        return row['until'] if row else None

    def pause(self, profile, until):
        self.run('INSERT OR REPLACE INTO pauses VALUES (?, ?)', profile, until)

    def full_until(self, profile, kind, limit, now):
        """When the minute of this profile has room again, or None when it has room now."""
        self.run('DELETE FROM sends WHERE at <= ?', now - RATE_WINDOW)
        row = self.one('SELECT count(*) AS n, min(at) AS oldest FROM sends WHERE profile = ? AND kind = ?',
                       profile, kind)
        return row['oldest'] + RATE_WINDOW if row['n'] >= limit else None

    def count(self, profile, kind, now):
        self.run('INSERT INTO sends VALUES (?, ?, ?)', profile, kind, now)


class T3:
    """Read-only, autocommit, every result fetched at once: no read transaction stays open."""

    def __init__(self, path):
        self.path, self.db, self.inode = path, None, None

    def open(self):
        """Returns True when a new connection was made."""
        inode = os.stat(self.path).st_ino
        if self.db and inode == self.inode:
            return False
        self.close()
        uri = f'file:{urllib.parse.quote(str(Path(self.path).resolve()))}?mode=ro'
        self.db = sqlite3.connect(uri, uri=True, timeout=1.5, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.inode = inode
        return True

    def close(self):
        if self.db:
            self.db.close()
            self.db = None

    def all(self, name, *args):
        return [dict(row) for row in self.db.execute(SQL[name], args).fetchall()]

    def one(self, name, *args):
        rows = self.all(name, *args)
        return rows[0] if rows else None

    def version(self):
        return self.db.execute('PRAGMA data_version').fetchall()[0][0]


class Tracker:
    def __init__(self, paths, config, store, log, clock):
        self.paths, self.config, self.store, self.log, self.clock = paths, config, store, log, clock
        self.t3 = T3(paths.t3)
        self.version = None
        self.full = True             # the next poll queries even when T3 did not change
        self.generation = None       # of the config last acted on
        self.drivers = {}            # provider instance -> driver

    # -- poll -------------------------------------------------------------------------------------

    def poll(self):
        """One pass over T3's records. Raises sqlite3.Error / OSError when T3 cannot be read."""
        now = self.clock()
        self.config.load()
        if self.config.generation != self.generation:
            self.generation, self.full = self.config.generation, True
        if self.t3.open():
            self.full, self.version = True, None
        version = self.t3.version()
        if version == self.version and not self.full and not self.due(now):
            return False
        with self.store.tx():
            self.scan(now)
        # Only now: a failed pass must run again although T3 did not change.
        self.version, self.full = version, False
        return True

    def due(self, now):
        return self.store.one("SELECT 1 AS x FROM turns WHERE phase = 'closed' OR "
                              "(phase = 'new' AND (wait IS NOT NULL OR look_at <= ?)) LIMIT 1", now) is not None

    def scan(self, now):
        """Only active runs are new: a turn that ended before it was seen can have no run to report to."""
        store, t3 = self.store, self.t3
        rows = {row['run_id']: row for row in t3.all('active')}
        for run_id, row in rows.items():
            store.add_turn(run_id, 'run', run_id, row['thread_id'], now)

        threads = {}                          # thread with a tracked run -> earliest run start
        tracked = []
        for turn in store.all("SELECT * FROM turns WHERE source = 'run' AND phase != 'done'"):
            row = rows.get(turn['ref']) or t3.one('run', turn['ref'])
            if row and text_of(row['started']) and valid_thread(row['thread_id']):
                started = threads.get(row['thread_id'])
                threads[row['thread_id']] = min(started, row['started']) if started else row['started']
            tracked.append((turn, row and self.run_view(row)))
        self.advance_all(tracked, now)

        for thread_id, since in threads.items():
            for found in t3.all('natives', thread_id, since):
                key = f"native:{found['subagent_id']}"
                if store.one('SELECT 1 AS x FROM turns WHERE key = ?', key):
                    continue
                row = t3.one('native', found['subagent_id'])
                if row and valid_thread(row['thread_id']):
                    store.add_turn(key, 'native', found['subagent_id'], row['thread_id'], now)
        tracked = []
        for turn in store.all("SELECT * FROM turns WHERE source = 'native' AND phase != 'done'"):
            row = t3.one('native', turn['ref'])
            tracked.append((turn, row and self.native_view(row)))
        self.advance_all(tracked, now)

    # -- one turn ---------------------------------------------------------------------------------

    def run_view(self, row):
        executed = driver = None
        if row['attempt']:
            for turn in self.t3.all('turns', row['attempt']):
                executed = text_of(turn['model']) or executed
                driver = text_of(turn['driver']) or driver
        return {'terminal': row['status'] not in ACTIVE, 'status': row['status'],
                'started': parse_ms(row['started']),
                'ended': parse_ms(row['completed_at'] or row['payload_completed']),
                'driver': driver or self.driver_of(row['instance']), 'executed': executed,
                'selected': text_of(row['selected']), 'parent': None}

    def native_view(self, row):
        driver = text_of(row['driver']) or text_of(row['payload_driver']) or self.driver_of(row['instance'])
        return {'terminal': row['status'] in TERMINAL or bool(row['completed_at']), 'status': row['status'],
                'started': parse_ms(row['started']), 'ended': parse_ms(row['completed_at']), 'driver': driver,
                'executed': text_of(row['selected']), 'selected': text_of(row['selected']), 'parent': row['parent']}

    def driver_of(self, instance):
        if not instance:
            return None
        if instance not in self.drivers:
            row = self.t3.one('driver', instance)
            if not row:
                return None
            self.drivers[instance] = row['driver']
        return self.drivers[instance]

    @staticmethod
    def runtime(turn, view):
        """The tool and model to report now, each None when unknown or outside Atoll's limits."""
        driver = view['driver']
        # Without an executed model (a new attempt that has not named it yet) keep what was said:
        # falling back to the selected model would look like a model change.
        if (turn['tool'] or turn['model']) and not view['executed']:
            return turn['tool'], turn['model']
        if not driver:
            return None, None
        tool = TOOLS.get(driver, driver)
        model = view['executed'] or view['selected']
        selected = view['selected']
        if driver == 'antigravity' and selected and model in [selected + s for s in EFFORT_SUFFIXES]:
            model = selected
        return (tool if tool != 't3' and len(tool) <= 64 else None,
                model if model and len(model) <= 128 else None)

    def advance_all(self, tracked, now):
        """Oldest start first: two runs of one thread seen in one pass must be reported in order."""
        for turn, view in sorted(tracked, key=lambda pair: pair[1] and pair[1]['started'] or 0):
            before = dict(turn)
            self.step(turn, view, now)
            if turn != before:
                self.store.save(turn)

    @staticmethod
    def finish(turn, now):
        turn.update(phase='done', done_at=now, look_at=None, wait=None, check_at=None)

    def step(self, turn, view, now):
        """Moves one tracked turn as far as T3's record allows. view is None when the row is gone."""
        if not valid_thread(turn['thread_id']):
            return self.finish(turn, now)
        started = self.started(turn)
        if view is None:
            if started:
                self.store.queue(self.log, turn, 'turn_ended', int(now * 1000), now, status='idle')
            return self.finish(turn, now)
        terminal = view['terminal']
        if view['started'] is None:
            if terminal:                      # never executed: nothing to report
                self.finish(turn, now)
            else:
                turn['look_at'] = None
            return
        # Closed by `off`, or so far only followed in dry-run: look at the running turn afresh.
        if turn['phase'] == 'closed' or self.config.live and started and not turn['live']:
            if terminal:
                return self.finish(turn, now)
            turn.update(phase='new', cycle=turn['cycle'] + 1, tool=None, model=None, look_at=now)

        if turn['phase'] == 'new':
            if terminal:                      # it ended before a run was seen: nothing at all
                return self.finish(turn, now)
            return self.prepare(turn, view, now)
        tool, model = self.runtime(turn, view)
        if (tool or model) and (tool, model) != (turn['tool'], turn['model']):
            turn.update(tool=tool, model=model)
            if turn['phase'] == 'open':
                at = max(int(now * 1000), turn['start_ms'] + 1)
                if terminal and view['ended']:      # detected late: keep it before the end
                    at = max(min(at, view['ended'] - 1), turn['start_ms'] + 1)
                self.store.queue(self.log, turn, 'turn_started', at, now)
        if terminal:
            if started:
                ended = view['ended'] or int(now * 1000)
                self.store.queue(self.log, turn, 'turn_ended', ended, now,
                                 status=self.status_word(turn, view, ended))
            self.finish(turn, now)

    def started(self, turn):
        """Is a start on its way, or may Atoll have one? Only then is there anything to end."""
        return turn['phase'] == 'open' or turn['phase'] == 'gated' and self.store.start_of(start_id(turn)) is not None

    def prepare(self, turn, view, now):
        """Finds bot and driver of a running turn, then hands it to the gate (phase 'gated')."""
        if not turn['bot']:
            if turn['look_at'] and now < turn['look_at']:
                return
            turn['bot'] = self.bot_of(turn['thread_id']) or None
            if not turn['bot']:
                since = max(turn['found'], view['started'] / 1000)   # a queued run waited before this
                turn['look_at'] = now if now - since < MARKER_FAST else now + MARKER_SLOW
                return
        turn['look_at'] = None
        usable = candidates(self.paths, self.config, turn['bot']) if self.config.wanted(turn['bot']) else []
        if not usable:
            turn['wait'] = None
            if usable is None:                # Atoll's config is unreadable: look again
                turn['look_at'] = now + MARKER_SLOW
            return
        if not view['driver']:
            turn['wait'] = turn['wait'] or now + DRIVER_WAIT
            if now < turn['wait']:
                return
        info = self.t3.one('thread', turn['thread_id']) or {}
        parent = view['parent'] or (info.get('parent') if info.get('relation') == 'subagent' else None)
        parent = parent if valid_thread(parent) else None
        tool, model = self.runtime(turn, view)
        turn.update(phase='gated', wait=None, tool=tool, model=model, start_ms=view['started'], check_at=now,
                    decision=None, parent_id=parent, ancestors=json.dumps(self.ancestors(parent)))

    def ancestors(self, parent):
        found = []
        while valid_thread(parent) and parent not in found and len(found) < ANCESTORS:
            found.append(parent)
            parent = (self.t3.one('thread', parent) or {}).get('parent')
        return found

    # -- bot, profile, status ---------------------------------------------------------------------

    def registry_bot(self, thread_id):
        try:
            uri = f'file:{urllib.parse.quote(str(self.paths.registry.resolve()))}?mode=ro'
            db = sqlite3.connect(uri, uri=True, timeout=0.5, isolation_level=None)
            try:
                rows = db.execute('SELECT bot FROM threads WHERE thread_id = ? ORDER BY updated_at DESC LIMIT 1',
                                  (thread_id,)).fetchall()
            finally:
                db.close()
        except (sqlite3.Error, OSError):
            return ''
        return bot_name(rows[0][0]) if rows else ''

    def bot_of(self, thread_id):
        """Marker, then registry, for the thread and up to 6 parents; then the project's marker."""
        current, seen, project = thread_id, set(), None
        while current and current not in seen and len(seen) <= 6:
            seen.add(current)
            info = self.t3.one('thread', current) or {}
            project = project or info.get('project_id')
            bot = marker_bot(info.get('worktree')) or self.registry_bot(current)
            if bot:
                return bot
            current = text_of(info.get('parent'))
        row = self.t3.one('project', project) if project else None
        return marker_bot(row['workspace_root']) if row else ''

    def status_word(self, turn, view, ended):
        """What `turn_ended` says (one of STATUSES). Only the thread's own, fresh status file counts."""
        if view['status'] != 'completed' or turn['source'] != 'run':
            return 'idle'
        info = self.t3.one('thread', turn['thread_id']) or {}
        folder = text_of(info.get('worktree'))
        if not folder or not os.path.isabs(folder) or info.get('relation') == 'subagent':
            return 'idle'
        path = Path(folder) / '.t3-status'
        if not path.is_file():
            path = Path(folder) / '.atoll-status'
        text, mtime = read_small(path, 64)
        if text is None or not view['started'] / 1000 <= mtime <= ended / 1000 + 5:
            return 'idle'
        words = text.split(None, 1)
        word = words[0] if words else ''
        if word in STATUSES:
            return word
        # done, failed, needs_input: the thread reports those itself; ours only says it stopped.
        return 'waiting' if word in ('done', 'failed', 'needs_input') else 'idle'

    # -- housekeeping -----------------------------------------------------------------------------

    def maintain(self):
        now = self.clock()
        with self.store.tx() as store:
            for row in store.all(f'SELECT turn_key AS key, max({HELD}) AS held, min(created) AS oldest '
                                 'FROM outbox o GROUP BY turn_key'):
                if not row['held'] and row['oldest'] < now - UNSTARTED_TTL:
                    store.run('DELETE FROM outbox WHERE turn_key = ?', row['key'])
                    self.log('expired the events of a turn whose start Atoll cannot have')
            store.run('DELETE FROM outbox WHERE created < ?', now - ACCEPTED_TTL)
            store.run("DELETE FROM turns WHERE phase = 'done' AND done_at < ? AND key NOT IN "
                      '(SELECT turn_key FROM outbox)', now - REMEMBER)
            store.run('DELETE FROM starts WHERE turn_key NOT IN (SELECT key FROM turns)')
            store.run('DELETE FROM threads WHERE used < ? AND thread_id NOT IN (SELECT thread_id FROM outbox) '
                      "AND thread_id NOT IN (SELECT thread_id FROM turns WHERE phase != 'done')",
                      now - THREAD_MEMORY)

    def close_open(self):
        """Queues an idle end for every turn that has a start out. Returns how many."""
        now = self.clock()
        self.config.load()
        closed = 0
        with self.store.tx() as store:
            for turn in store.all("SELECT * FROM turns WHERE phase IN ('open', 'gated')"):
                if self.started(turn):
                    store.queue(self.log, turn, 'turn_ended', int(now * 1000), now, status='idle')
                    closed += 1
                turn.update(phase='closed', check_at=None)
                store.save(turn)
        return closed


# ---- sending -------------------------------------------------------------------------------------

def build_body(event_id, data, alias, with_runtime):
    """The only place that makes a request body: a fixed list of fields, nothing else from T3,
    and no status that could finish a run."""
    thread = {'id': data['thread_id']}
    if data['parent_id']:
        thread['parent_id'] = data['parent_id']
    body = {'event_id': event_id, 'kind': data['kind'], 'alias': alias, 'harness': 't3', 'thread': thread,
            'occurred_at': iso(data['at']), 'seq': data['at'] * 1000, 'deliver': False}
    if data['kind'] == 'turn_ended':
        body['status'] = data['status'] if data['status'] in STATUSES else 'idle'
    if with_runtime and (data['tool'] or data['model']):
        runtime = {name: data[name] for name in ('tool', 'model') if data[name]}
        body['runtime'] = dict(runtime, turn_id=data['turn_id'])
    return body


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None          # a redirect must not carry the key anywhere else


def request(url, key, timeout, body=None):
    """GET, or POST with a body. (status, headers, text); status None: no answer."""
    handlers = [NoRedirect()]
    if url.startswith('http:'):                 # loopback only: never through a proxy
        handlers.append(urllib.request.ProxyHandler({}))
    headers = {'Authorization': f'Bearer {key}', 'User-Agent': 'grokbot-turn-runtime'}
    if body is not None:
        headers['Content-Type'] = 'application/json'
        body = json.dumps(body).encode()
    call = urllib.request.Request(url, body, headers, method='GET' if body is None else 'POST')
    try:
        with urllib.request.build_opener(*handlers).open(call, timeout=timeout) as response:
            return response.status, response.headers, response.read(READ_MAX).decode('utf-8', 'replace')
    except urllib.error.HTTPError as error:
        try:
            text = error.read(4096).decode('utf-8', 'replace')
        except (OSError, http.client.HTTPException):
            text = ''
        return error.code, error.headers, text
    except (OSError, http.client.HTTPException, ValueError):
        return None, {}, ''


def error_codes(text):
    """The error codes of an answer, whatever shape the error has."""
    try:
        answer = json.loads(text)
        parts = [answer, answer.get('error')]
    except (ValueError, AttributeError, RecursionError):
        return [], ''
    codes = [p.get('code') for p in parts if isinstance(p, dict)]
    return codes, json.dumps([answer.get('error'), answer.get('message')])


def rejects_runtime(text):
    """A 400 INVALID_AGENT_EVENT that names runtime."""
    codes, said = error_codes(text)
    return 'INVALID_AGENT_EVENT' in codes and 'runtime' in said


def retry_after(headers, now):
    value = headers.get('Retry-After') if headers else None
    if not value:
        return 0
    try:
        seconds = int(value)
    except ValueError:
        try:
            seconds = email.utils.parsedate_to_datetime(value).timestamp() - now
        except (TypeError, ValueError):
            return 0
    return min(max(seconds, 0), 3600)


class Unknown(Exception):
    """Atoll's answer is not known, so nothing may be sent. until: no point asking before this."""

    def __init__(self, until=None):
        super().__init__()
        self.until = until


def each(items):
    """A list of objects from an answer, or Unknown."""
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise Unknown()
    return items


class Gate:
    """Reads Atoll to decide whether an event can be sent without creating a run."""

    def __init__(self, store, log, clock, timeout):
        self.store, self.log, self.clock, self.timeout = store, log, clock, timeout
        self.cache = {}
        self.locks = {}
        self.guard = threading.Lock()
        # Of this thread's current start() or end(): oldest = age of what the answer rests on,
        # unlinked = age of "the sub-agent has no task link", when it rests on that.
        self.local = threading.local()

    def begin(self):
        self.local.oldest, self.local.unlinked = self.clock(), None

    def stale(self):
        """Is the last start() or end() of this thread too old to send on by now?"""
        now, unlinked = self.clock(), self.local.unlinked
        return now - self.local.oldest > SNAPSHOT_AGE or unlinked is not None and now - unlinked > LINK_AGE

    def read(self, choice, path, gone=()):
        """One GET. None for a status in `gone`; Unknown for anything but a whole JSON object."""
        profile, now = choice['profile'], self.clock()
        with self.store.lock:
            until = self.store.paused_until(profile, now) or self.store.full_until(profile, 'read', READ_RATE, now)
            if until or not choice['key']:
                raise Unknown(until)
            self.store.count(profile, 'read', now)
        url = f"{choice['base']}/api/orgs/{urllib.parse.quote(choice['org'], safe='')}/{path}"
        status, headers, text = request(url, choice['key'], self.timeout())
        if status in (401, 429):
            until = now + (PAUSE_401 if status == 401 else retry_after(headers, now) or RATE_WINDOW)
            self.store.pause(profile, until)
            self.log(f'read profile={profile} http={status} paused')
            self.store.error(f'profile {profile} paused: {status}')
            raise Unknown(until)
        if status in gone:
            return None
        try:
            data = json.loads(text) if status == 200 else None
        except (ValueError, RecursionError):
            data = None
        if not isinstance(data, dict):
            self.store.error(f'read failed: http={status or "none"}')
            raise Unknown()
        return data

    def runs(self, choice):
        """read_runs(), at most SNAPSHOT_AGE old and kept per profile; a failure is remembered as long."""
        profile = choice['profile']
        with self.guard:
            lock = self.locks.setdefault(profile, threading.Lock())
        with lock:                       # one read at a time per profile, the others use its answer
            now, hit = self.clock(), self.cache.get(profile)
            if not hit or not 0 <= now - hit[0] <= SNAPSHOT_AGE:
                try:
                    hit = now, self.read_runs(choice), None
                except Unknown as error:
                    hit = now, None, error
                self.cache[profile] = hit
        self.local.oldest = min(self.local.oldest, hit[0])
        if hit[2]:
            raise Unknown(hit[2].until)
        return hit[1]

    def read_runs(self, choice):
        """The agent's active runs, from all pages, as two maps of thread id -> run id. own: the run was
        made for the thread (Atoll finds it again once it is closed, and refuses another event).
        routed: any run that holds the thread now."""
        own, routed, seen, offset = {}, {}, set(), 0
        for _ in range(PAGES):
            data = self.read(choice, f'executions?active=true&limit=100&offset={offset}')
            items, total = each(data.get('executions')), data.get('total')
            if type(total) is not int:
                raise Unknown()
            for item in items:
                run, routing = text_of(item.get('id')), item.get('routing')
                if not run:
                    raise Unknown()
                seen.add(run)
                if not isinstance(routing, dict) or routing.get('harness') != 't3' \
                        or item.get('state') not in RUN_STATES or not text_of(routing.get('thread_id')):
                    continue
                thread_id = routing['thread_id']
                routed.setdefault(thread_id, run)
                if item.get('harness_kind') == 't3' and item.get('external_run_id') == thread_id:
                    own.setdefault(thread_id, run)
            if len(seen) >= total:
                return own, routed
            offset += len(items)
            if not items or offset >= total:
                break
        raise Unknown()                  # runs are missing from what was read

    def linked(self, choice, thread_id):
        """Does the thread have a task link of its own? Never cached, and always the last read before a
        POST: a person can link a thread at any moment, and an event then creates a run."""
        asked = self.clock()
        data = self.read(choice, f"agent-threads?thread_id={urllib.parse.quote(thread_id, safe='')}&limit=100")
        rows = each(data.get('threads'))
        if not all('issue_id' in row for row in rows):
            raise Unknown()
        linked = any(row['issue_id'] is not None for row in rows)
        if not linked:
            self.local.unlinked = asked
        return linked

    def closed_own_run(self, choice, run_id, thread_id):
        """Is this a closed run that was made for the thread? Read afresh."""
        data = self.read(choice, f"executions/{urllib.parse.quote(run_id, safe='')}", gone=(403, 404))
        if data is None:
            return False
        run = data.get('execution')
        if not isinstance(run, dict) or not text_of(run.get('state')):
            raise Unknown()
        return run['state'] in CLOSED_STATES and run.get('harness_kind') == 't3' \
            and run.get('external_run_id') == thread_id

    def history(self, choice, thread_id, start):
        """The thread's rows of Atoll's event report (every event, in the order the database took it) since
        shortly before the turn started. None when the start is not among them: Atoll never recorded
        it. Read afresh; Unknown unless the report is whole."""
        since = iso(int((start['since'] - CLOCK_MARGIN) * 1000))
        rows = {}
        for _ in range(REPORT_PAGES):
            data = self.read(choice, f"agent-events/report?since={urllib.parse.quote(since, safe='')}"
                                     f'&limit={REPORT_LIMIT}')
            page, truncated = each(data.get('events')), data.get('truncated')
            if type(truncated) is not bool or not all(
                    text_of(row.get('event_id')) and text_of(row.get('received_at'))
                    and isinstance(row.get('thread_id'), str)
                    and isinstance(row.get('transition', 0), (str, type(None))) for row in page):
                raise Unknown()
            known = len(rows)
            rows.update((row['event_id'], row) for row in page)
            if not truncated:
                found = [row for row in rows.values() if row['thread_id'] == thread_id]
                return found if any(row['event_id'] in start['ids'] for row in found) else None
            if len(rows) == known:
                break
            since = page[-1]['received_at']       # inclusive: repeats are dropped by id
        raise Unknown()

    def start(self, thread_id, ancestors, order):
        """(profile, run id) that a turn_started may use, or (None, None) when there is no run."""
        self.begin()
        unknown = None
        for choice in order:
            try:
                own, routed = self.runs(choice)
                if thread_id in own:
                    return choice, own[thread_id]
                # A sub-agent counts for its parent's run, but only without a task link of its own. Such an
                # event is unlinked and can create nothing, so the parent's run may hold it by routing alone.
                above = next((routed[a] for a in ancestors if a in routed), None)
                if above and not self.linked(choice, thread_id):
                    return choice, above
            except Unknown as error:
                unknown = error
        if unknown:
            raise unknown
        return None, None

    def end(self, thread_id, ancestors, start, order):
        """The profile that a turn_ended may use, or None when it must not be sent."""
        self.begin()
        unknown = None
        for choice in order:
            try:
                if self.may_end(choice, thread_id, ancestors, start):
                    return choice
            except Unknown as error:
                unknown = error
        if unknown:
            raise unknown
        return None

    def may_end(self, choice, thread_id, ancestors, start):
        # A start without an answer (not accepted) is ended only when Atoll shows that it has it.
        if ancestors:
            if not start['accepted'] and self.history(choice, thread_id, start) is None:
                return False
            if not self.linked(choice, thread_id):
                return True
        own, routed = self.runs(choice)
        active = thread_id in own
        if not active and (thread_id in routed or choice['profile'] != start['profile']
                           or not self.closed_own_run(choice, start['run_id'], thread_id)):
            return False
        if active and start['accepted']:
            return True
        # Read after the run was seen closed, so that an event that closed it is in the report.
        rows = self.history(choice, thread_id, start)
        if rows is None or active:
            return rows is not None
        # After a run that an event closed, Atoll opens a new one for the next event.
        if any(row['transition'] in ('applied_succeeded', 'applied_failed') for row in rows):
            return False
        turns = self.store.all('SELECT key, n FROM turns WHERE thread_id = ?', thread_id)
        ours = {event_id(turn['key'], n) for turn in turns for n in range(1, turn['n'] + 1)}
        # One of our events must have become the thread's current one. Else an event from before the report
        # can still be current, and its late replay can close the run without a row here.
        if not any(row['event_id'] in ours and row['transition'] not in (None, 'stale') for row in rows):
            return False
        if any(row['event_id'] not in ours and row['transition'] is None for row in rows):
            raise Unknown()                       # Atoll has not applied another sender's event yet
        return True


class Sender:
    """Looks for runs and delivers the outbox: several threads at once, one job at a time per T3 thread."""

    def __init__(self, paths, config, store, log, clock, timeout=TIMEOUT):
        self.paths, self.config, self.store, self.log, self.clock = paths, config, store, log, clock
        self.timeout = timeout
        self.gate = Gate(store, log, clock, self.time_left)
        self.busy = set()
        self.deadline = None
        self.stopping = False
        self.wakeup = threading.Condition()
        self.threads = []

    def time_left(self):
        if not self.deadline:
            return self.timeout
        return max(min(self.timeout, self.deadline - time.monotonic()), 0.1)

    # -- claim ------------------------------------------------------------------------------------

    def claim(self):
        """The next job: an event to deliver or a turn to look for a run for. Or None."""
        self.config.load()
        if self.stopping:
            return None
        now, cache = self.clock(), {}
        with self.store.lock:
            heads = self.store.all('SELECT * FROM outbox WHERE id IN (SELECT min(id) FROM outbox GROUP BY thread_id) '
                                   'AND next_at <= ? ORDER BY id', now)
            for event in heads:
                if event['thread_id'] in self.busy:
                    continue
                data = json.loads(event['data'])
                if data['live'] != self.config.live:
                    # A live event waits for live mode; a dry-run one has nothing left to say.
                    if not data['live']:
                        self.store.run('DELETE FROM outbox WHERE id = ?', event['id'])
                    continue
                usable = self.usable(cache, event['bot'])
                if usable is None:
                    self.defer(event, now + MARKER_SLOW)
                    continue
                if not usable:
                    self.store.run('DELETE FROM outbox WHERE id = ?', event['id'])
                    self.log.event(event['bot'], data, 'dropped-no-profile')
                    continue
                order = self.order(event['thread_id'], data['parent_id'], usable, event['refused'].split())
                if not order:
                    self.refuse(event, data, now)
                    continue
                until = self.blocked(order, now, post=data['live'])
                if until:
                    self.defer(event, until)
                    continue
                self.busy.add(event['thread_id'])
                return 'event', event, data, order
            for turn in self.store.all("SELECT * FROM turns WHERE phase = 'gated' AND check_at <= ? "
                                       'ORDER BY check_at', now):
                if turn['thread_id'] in self.busy:
                    continue
                thread = self.store.thread(turn['thread_id'], now)
                usable = self.usable(cache, turn['bot']) if self.config.wanted(turn['bot']) else []
                order = usable and self.order(turn['thread_id'], turn['parent_id'], usable, [])
                until = (thread['refused_until'] if thread['refused_until'] > now
                         else now + MARKER_SLOW if not order else self.blocked(order, now))
                if until:
                    self.store.run('UPDATE turns SET check_at = ? WHERE key = ?', until, turn['key'])
                    continue
                self.busy.add(turn['thread_id'])
                return 'turn', turn, order
        return None

    def usable(self, cache, bot):
        if bot not in cache:
            cache[bot] = candidates(self.paths, self.config, bot)
        return cache[bot]

    def order(self, thread_id, parent_id, usable, refused):
        """Profiles to try: the thread's remembered owner, its parent's, then config order."""
        by_name = {c['profile']: c for c in usable}
        owners = [self.store.one('SELECT owner FROM threads WHERE thread_id = ?', t) for t in (thread_id, parent_id)]
        names = [row['owner'] for row in owners if row] + list(by_name)
        return [by_name[n] for n in dict.fromkeys(names) if n in by_name and n not in refused]

    def blocked(self, order, now, post=False):
        """When the first of these profiles is free again, or None when one is free now."""
        waits = []
        for choice in order:
            profile = choice['profile']
            if not choice['key'] and not self.store.paused_until(profile, now):
                self.store.pause(profile, now + PAUSE_401)
                self.log(f'profile={profile} no-key-paused')
                self.store.error(f'profile {profile} paused: no key')
            until = self.store.paused_until(profile, now)
            if not until and post:
                until = self.store.full_until(profile, 'post', RATE, now)
            if not until:
                return None
            waits.append(until)
        return min(waits)

    def defer(self, event, when):
        self.store.run('UPDATE outbox SET next_at = ? WHERE id = ?', when, event['id'])

    def refuse(self, event, data, now):
        """Every profile got 403: another agent owns the thread. Leave it alone for a while."""
        self.store.thread(event['thread_id'], now)
        self.store.run('UPDATE threads SET owner = NULL, refused_until = ? WHERE thread_id = ?',
                       now + REFUSED_FOR, event['thread_id'])
        self.store.run('DELETE FROM outbox WHERE thread_id = ?', event['thread_id'])
        self.log.event(event['bot'], data, 'dropped-all-refused')

    # -- jobs -------------------------------------------------------------------------------------

    def deliver(self, job):
        thread_id = job[1]['thread_id']
        try:
            (self.send_event if job[0] == 'event' else self.find_run)(*job[1:])
        finally:
            with self.store.lock:
                self.busy.discard(thread_id)

    def find_run(self, turn, order):
        """For a turn without a start: queue it once Atoll has a run that it belongs to."""
        decision, until = None, None
        try:
            choice, _ = self.gate.start(turn['thread_id'], json.loads(turn['ancestors'] or '[]'), order)
            if not choice:
                decision = 'skip no-run'
        except Unknown as error:
            decision, until = 'skip unknown', error.until
        with self.store.tx() as store:
            turn = store.one("SELECT * FROM turns WHERE key = ? AND phase = 'gated'", turn['key'])
            if not turn:
                return                   # it ended or was closed in the meantime
            now = self.clock()
            if decision:
                if decision != turn['decision']:
                    self.log.event(turn['bot'], dict(turn, kind='turn_started', status=None), decision)
                turn.update(check_at=until or now + RUN_CHECK, decision=decision)
            else:
                turn.update(phase='open', live=int(self.config.live), check_at=None, decision=None)
                turn['start_ms'] = store.queue(self.log, turn, 'turn_started', turn['start_ms'], now)
            store.save(turn)

    def send_event(self, event, data, order):
        """Asks the gate again (the answer is at most 10 s old), then posts."""
        start = self.store.start_of(data['start'])
        run_id = None
        try:
            if data['kind'] == 'turn_started':
                choice, run_id = self.gate.start(data['thread_id'], data['ancestors'], order)
            elif start:
                choice = self.gate.end(data['thread_id'], data['ancestors'], start, order)
                run_id = start['run_id']
            else:
                choice = None            # no start, nothing to end
        except Unknown as error:
            with self.store.tx():
                return self.retry(event, data, 'skip unknown', error.until)
        now = self.clock()
        with self.store.tx() as store:
            if not choice and event['refused']:
                return self.refuse(event, data, now)     # 403, and no other profile has a run for it
            if not choice:
                store.run('DELETE FROM outbox WHERE id = ?', event['id'])
                if data['kind'] == 'turn_started':
                    # It can start again when a run appears. A try without an answer stays on record.
                    store.run("UPDATE turns SET phase = 'gated', check_at = ?, decision = 'skip no-run' "
                              "WHERE key = ? AND phase = 'open'", now + RUN_CHECK, event['turn_key'])
                nothing_to_end = data['kind'] == 'turn_ended' and not start
                return self.log.event(event['bot'], data, 'skip never-started' if nothing_to_end else 'skip no-run')
            if not data['live']:
                self.accepted(event, data, choice, run_id)
                return self.log.event(event['bot'], data, 'would-send')
            until = self.blocked([choice], now, post=True)
            if until:
                return self.defer(event, until)
            if self.gate.stale():              # slow reads: ask again, with fresh answers
                return self.retry(event, data, 'skip stale')
            store.count(choice['profile'], 'post', now)
            if data['kind'] == 'turn_started':
                self.remember_start(event, data, choice, run_id)
        body = build_body(event['event_id'], data, choice['alias'], not event['no_runtime'])
        url = f"{choice['base']}/api/orgs/{urllib.parse.quote(choice['org'], safe='')}/agent-events"
        status, headers, text = request(url, choice['key'], self.time_left(), body)
        with self.store.tx():
            self.settle(event, data, choice, run_id, status, headers, text)

    def remember_start(self, event, data, choice, run_id, accepted=False):
        """Written before a turn_started is posted, so that a lost answer or a crash still leaves it on
        record; and again when Atoll takes it. The run is remembered: its end is judged by what became of it."""
        # since: the turn's own start time, when that is earlier. An event from before it can never be equal
        # in time to our start, so what the start passed can no longer be applied.
        record = self.store.start_of(data['start']) or \
            {'accepted': 0, 'since': min(self.clock(), data['at'] / 1000), 'ids': []}
        record['accepted'] = int(accepted or record['accepted'])
        if event['event_id'] not in record['ids']:
            record['ids'].append(event['event_id'])
        self.store.run('INSERT OR REPLACE INTO starts VALUES (?, ?, ?, ?, ?, ?, ?)', data['start'], event['turn_key'],
                       record['accepted'], run_id, choice['profile'], record['since'], json.dumps(record['ids']))

    def accepted(self, event, data, choice, run_id):
        self.store.run('DELETE FROM outbox WHERE id = ?', event['id'])
        if data['live']:
            self.store.thread(event['thread_id'], self.clock())
            self.store.run('UPDATE threads SET owner = ? WHERE thread_id = ?', choice['profile'], event['thread_id'])
        if data['kind'] == 'turn_started':
            self.remember_start(event, data, choice, run_id, accepted=True)

    def retry(self, event, data, why, until=None, least=0):
        """Keeps the event: until a known time, else with a backoff."""
        if until:
            self.defer(event, until)
        else:
            attempts = event['attempts'] + 1
            delay = BACKOFF_MIN * 2 ** min(attempts - 1, 16) * random.uniform(1, 1.25)
            self.store.run('UPDATE outbox SET attempts = ?, next_at = ? WHERE id = ?', attempts,
                           self.clock() + max(min(delay, BACKOFF_MAX), least), event['id'])
        self.log.event(event['bot'], data, why)

    def settle(self, event, data, choice, run_id, status, headers, text):
        store, now = self.store, self.clock()
        bot = event['bot']
        # 409 closed thread is the normal answer to the end of a run that the agent closed. For a start it
        # is a refusal like any other 4xx.
        closed = status == 409 and data['kind'] == 'turn_ended' and 'EXECUTION_THREAD_CLOSED' in error_codes(text)[0]
        if status and 200 <= status < 300 or closed:
            self.accepted(event, data, choice, run_id)
            return self.log.event(bot, data, status)
        if status == 400 and not event['no_runtime'] and rejects_runtime(text):
            store.run('UPDATE outbox SET no_runtime = 1 WHERE id = ?', event['id'])
            return self.log.event(bot, data, '400-retry-without-runtime')
        if status in (401, 429):
            seconds = PAUSE_401 if status == 401 else retry_after(headers, now) or RATE_WINDOW
            store.pause(choice['profile'], now + seconds)
            self.defer(event, now + seconds)
            store.error(f'profile {choice["profile"]} paused: {status}')
            return self.log.event(bot, data, f'{status}-paused')
        if status == 403:
            store.run('UPDATE outbox SET refused = ? WHERE id = ?',
                      f"{event['refused']} {choice['profile']}".strip(), event['id'])
            return self.log.event(bot, data, 403)
        store.error(f'send failed: http={status or "none"}')
        if status and 400 <= status < 500 and status != 408:
            store.run('DELETE FROM outbox WHERE id = ?', event['id'])
            return self.log.event(bot, data, f'{status}-dropped')
        self.retry(event, data, f'{status or "none"}-retry', least=retry_after(headers, now))

    def drain(self):
        """Does everything that is due, one by one, in this thread."""
        while job := self.claim():
            self.deliver(job)

    def work(self):
        while not self.stopping:
            try:
                job = self.claim()
                if job:
                    self.deliver(job)
                    continue
            except Exception as error:      # a worker must outlive any one bad event
                self.log(f'sender-error {type(error).__name__}')
                time.sleep(1)
            with self.wakeup:
                self.wakeup.wait(0.5)

    def start(self):
        self.threads = [threading.Thread(target=self.work, daemon=True) for _ in range(WORKERS)]
        for thread in self.threads:
            thread.start()

    def wake(self):
        with self.wakeup:
            self.wakeup.notify_all()

    def stop(self, wait=0.5):
        """A request still in flight is abandoned: its event stays and goes again with the same id."""
        self.stopping = True
        self.wake()
        end = time.monotonic() + wait
        for thread in self.threads:
            thread.join(max(end - time.monotonic(), 0))


# ---- the program ---------------------------------------------------------------------------------

class App:
    def __init__(self, paths, clock=time.time, timeout=TIMEOUT):
        os.umask(0o077)
        paths.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.paths = paths
        self.log = Log(paths.state / 'turn-runtime.log')
        self.config = Config(paths.state / 'config.json', self.log)
        self.store = Store(paths.state / 'state.sqlite')
        self.tracker = Tracker(paths, self.config, self.store, self.log, clock)
        self.sender = Sender(paths, self.config, self.store, self.log, clock, timeout)
        self.clock = clock

    def close(self):
        self.tracker.t3.close()
        with self.store.lock:                # a sender thread may still be writing
            self.store.db.close()
        self.log.handler.close()

    def serve(self):
        stop = []
        for number in (signal.SIGTERM, signal.SIGINT):
            signal.signal(number, lambda *_: stop.append(True))
        self.config.load()
        self.log(f"service started mode={self.config.data['mode']}")
        self.sender.start()
        backoff, retry_at, logged_at, maintain_at = 1, 0, float('-inf'), 0
        while not stop:
            now = time.monotonic()
            if now >= retry_at:
                try:
                    self.tracker.poll()
                    backoff = 1
                except Exception as error:
                    # T3 locked, missing or changed. Only the type: messages may carry paths.
                    self.tracker.t3.close()
                    retry_at, backoff = now + backoff, min(backoff * 2, 60)
                    if now - logged_at >= 60:
                        logged_at = now
                        self.log(f'poll-error {type(error).__name__}')
                        self.store.error(f'poll failed: {type(error).__name__}')
            if now >= maintain_at:
                maintain_at = now + 60
                try:
                    self.tracker.maintain()
                except sqlite3.Error as error:
                    self.log(f'maintenance-error {type(error).__name__}')
            self.sender.wake()
            until = time.monotonic() + self.config.data['poll_seconds']
            while not stop and time.monotonic() < until:
                time.sleep(0.1)
        self.sender.stop()
        self.log('service stopped')

    def close_open(self, limit=20):
        """For `off`: ends what Atoll believes is running, then sends for at most `limit` seconds."""
        closed = self.tracker.close_open()
        self.store.run('UPDATE outbox SET next_at = 0')
        self.sender.deadline = time.monotonic() + limit
        self.sender.start()
        while (remaining := self.sender.deadline - time.monotonic()) > 0:
            with self.store.lock:
                # A retry that falls inside the limit is worth waiting for. Live events wait in dry-run.
                pending = self.sender.busy or self.store.one(
                    'SELECT 1 AS x FROM outbox WHERE id IN (SELECT min(id) FROM outbox GROUP BY thread_id) '
                    "AND next_at <= ? AND json_extract(data, '$.live') = ?", self.clock() + remaining, self.config.live)
            if not pending:
                break
            time.sleep(0.05)
        self.sender.stop()
        left = self.store.one('SELECT count(*) AS n FROM outbox')['n']
        return closed, left


@contextmanager
def single_instance(state, wait=0):
    """Holds the lock file. Raises BlockingIOError when another copy has it."""
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(os.open(state / 'lock', os.O_RDWR | os.O_CREAT, 0o600), 'r+') as handle:
        end = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise
                time.sleep(0.1)
        yield


def status(paths):
    config = Config(paths.state / 'config.json', lambda line: None)
    config.load()
    only = config.data['only_bots']
    print(f"mode:        {config.data['mode']}")
    print(f"bots:        {only if only == '*' else ', '.join(map(str, only)) or 'none'}")
    if config.error:
        print(f'config:      {config.error}')
    turns = waiting = outbox = 0
    error = None
    database = paths.state / 'state.sqlite'
    if database.exists():
        db = sqlite3.connect(f'file:{urllib.parse.quote(str(database.resolve()))}?mode=ro', uri=True, timeout=5)
        try:
            started = "EXISTS (SELECT 1 FROM starts WHERE id = turns.key || '#' || turns.cycle)"
            turns = db.execute(f"SELECT count(*) FROM turns WHERE phase = 'open' "
                               f"OR phase = 'gated' AND {started}").fetchone()[0]
            waiting = db.execute(f"SELECT count(*) FROM turns WHERE phase = 'gated' AND NOT {started}").fetchone()[0]
            outbox = db.execute('SELECT count(*) FROM outbox').fetchone()[0]
            error = db.execute("SELECT v FROM meta WHERE k = 'last_error'").fetchone()
        finally:
            db.close()
    print(f'open turns:  {turns}')
    print(f'no run yet:  {waiting}')
    print(f'outbox:      {outbox}')
    print(f"last error:  {error[0] if error else 'none'}")


def main(argv=None):
    parser = argparse.ArgumentParser(description='Report T3 turns to Atoll.')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--close-open', action='store_true', help='end the open turns and send (used by off)')
    group.add_argument('--status', action='store_true')
    args = parser.parse_args(argv)
    paths = Paths()
    if args.status:
        status(paths)
        return 0
    try:
        with single_instance(paths.state, wait=5 if args.close_open else 0):
            app = App(paths)
            if args.close_open:
                closed, left = app.close_open()
                print(f'closed {closed} open turn(s), {left} event(s) still waiting')
            else:
                app.serve()
            app.close()
    except BlockingIOError:
        print('turn-runtime: another copy is running', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
