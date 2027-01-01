# Plan: report the tool and model of each T3 turn to Atoll (BOA-9630)

A small separate systemd user service reads T3's run records read-only and posts
`turn_started` / `turn_ended` events to Atoll with `runtime: {tool, model, turn_id}`.
It never touches the hooks, `notify.sh`, the callbacks or `~/.grokbot-hooks/config`.

## Files

| File | What |
| --- | --- |
| `turn-runtime/turn_runtime.py` | The service. Python 3.12, standard library only, one file |
| `turn-runtime/turn-runtime.sh` | `install`, `uninstall`, `on`, `off`, `status`, `log` |
| `turn-runtime/grokbot-turn-runtime.service` | systemd user unit template |
| `turn-runtime/config.example.json` | Default config, copied on install when none exists |
| `tests/turn-runtime-test.py` | Tests: a fixture T3 database and a local fake Atoll server |
| `docs/turn-runtime.md` | User docs, linked from `README.md` |

Installed to `~/.grokbot-hooks/turn-runtime/` (700; files 600, scripts 700). State, outbox
and log live there too. `install.sh` / `uninstall.sh` stay unchanged.

## What T3 records (T3 0.1.18, `~/.t3/userdata/statev2.sqlite`)

Prefix `orchestration_v2_projection_`:
- `runs`: `run_id`, `thread_id`, `status`, `completed_at`, `provider_instance_id`; payload `startedAt`,
  `modelSelection.model`, `activeAttemptId`. Active statuses `queued preparing starting running waiting`
  have the partial index `..._runs_recovery_idx` (0 ms). Terminal: `completed failed cancelled interrupted
  rolled_back`. A run with no `startedAt` never executed: report nothing for it.
- `provider_turns` (index on `run_attempt_id`): payload `model` is the model that REALLY ran, set within a
  second of the start and changed when the provider reroutes; payload `nativeTurnRef.driver` is the driver.
  Join on `runs.payload.activeAttemptId = provider_turns.run_attempt_id`. This is where a model change
  inside a turn shows. A steering restart makes a new attempt in the same run: same turn.
- `provider_sessions`: `driver`, `provider_instance_id`. Gives the instance -> driver map.
- `threads`: payload `worktreePath`, `lineage.parentThreadId`, `lineage.relationshipToParent` (`subagent`).
- `subagents`: `app_owned` children have their own runs. `provider_native` children have a `child_thread_id`
  but NO runs, so the row itself is the turn (`driver`, payload `model`, `status`, `started_at`,
  `completed_at`). Skip rows with no `child_thread_id` (driver `remote`).
- `turn_items` with `type='user_message'` has an index on `(thread_id, ordinal)`: the launch brief.
- `projection_projects` (no prefix): `project_id`, `workspace_root`.

## Reading

- `file:...?mode=ro` URI, `timeout` 1.5 s, autocommit, always `fetchall()` at once. Never an open read
  transaction, never a write, never a full scan. Poll every 1 s (config `poll_seconds`).
- First check `PRAGMA data_version`; when it did not change and nothing is pending, do no query.
- Each poll: (a) active runs through the recovery index; (b) new runs with `rowid > cursor` (catches a run
  that starts and ends between two polls); (c) tracked runs that left the active set, by primary key;
  (d) model and driver of tracked runs; (e) provider-native sub-agents of threads with a tracked run, by
  `thread_id` and `started_at >= run start`, tracked until their own terminal status.
- Any sqlite error: log once per minute, reopen later with backoff. A new inode also reopens. If the largest
  rowid is below the cursor (rebuilt table), set the cursor to it.
- First start ever: cursor = largest rowid, track only the runs active now. No history.
- A run found by the cursor that ended more than 6 hours ago is skipped. A finished run is remembered for
  7 days and never reported again.

## Own state

`state.sqlite` (mode 600, WAL) next to the service: `meta` (cursor), `turns` (run key, thread, parent, bot,
phase, reported tool/model, event count), `threads` (last seq, owner profile), `outbox` (events waiting).
One transaction covers "turn changed" and "event queued", so a crash neither repeats nor loses an event.
Event ids are UUIDv5 of (run key, event number), so a resend of the same event has the same id.

## Events

`{event_id, kind, alias, harness: "t3", thread: {id, parent_id?}, status?, occurred_at, seq, deliver: false,
runtime: {tool, model, turn_id}}`. Nothing else. Build the body from a fixed allow-list in one function.

- `turn_id` = UUIDv5 of the run key. (T3 run ids reach 167 characters, the limit is 128.)
- tool: `claudeAgent` -> `claude-code`, `codex`, `antigravity`, `opencode`, `cursor`,
  `githubCopilot` -> `github-copilot`; another driver goes out by its own name; never `t3`.
- model: the executed model, else the selected one. Antigravity appends the thinking level
  (`gemini-helium` runs as `gemini-helium-high`): when executed = selected + `-low|-medium|-high|-xhigh|-max`,
  send the selected name, so that it is not a false model change. `auto` goes out as it is; when T3
  then records the model that `auto` chose, that is a model change.
- A value outside Atoll's limits (tool 64, model 128, characters) is left out.
- No driver known yet for an instance: wait up to 3 s, then start without `runtime`, and send the change later.
- Model or tool change: one more `turn_started`, new `event_id`, higher `seq`, same `turn_id`.
  `occurred_at` = detection time, kept after the start and before the end.
- `occurred_at` of start and end: T3's `startedAt` and `completedAt`. Per thread strictly increasing.
- `seq`: microseconds of `occurred_at`, always above the thread's last `seq`.

## Status on `turn_ended`

Atoll maps `milestone idle waiting` -> execution `waiting`, `done` -> `succeeded` (needs a note), `failed`
-> `failed`, `needs_input` -> opens a human-attention item or notifies the owner. Any other word leaves the
run `running` for ever. So:

| Case | Sent |
| --- | --- |
| run `completed`, `.t3-status` written during this run, word `milestone`, `idle`, `waiting`, `failed` | that word |
| the same, word `done` | `done Reported done.` A fixed text, the same one Atoll uses itself; never the real note |
| the same, word `needs_input` | `waiting`. The thread makes its own ask; ours must not make a second one |
| no file, old file, unknown word, no own worktree, a sub-agent | `idle` |
| run `failed`, `cancelled`, `interrupted`, `rolled_back`, or its row is gone | `idle` |

"Written during this run" = mtime between the run's start and its end + 5 s. Read only the first word, 64
bytes at most. Also `.atoll-status`, like `notify.sh`. A sub-agent shares its parent's folder, so its
status is never read.

## Which bot, which key

Bot of a thread, first match: marker in its `worktreePath` (`.t3-callback`, then `.atoll` /
`.atoll/marker.json` `agent`), the registry row by thread id in `~/.grokbot-hooks/threads.sqlite`
(read-only), then the same two for each parent (6 levels, cycle safe), then the marker in the project's
`workspace_root`. None: send nothing. The marker is often written some seconds after the first turn starts,
so look again every poll for 2 minutes, then every 30 s while the run is active, and once more at its end.
The late start keeps T3's real start time.

Config `~/.grokbot-hooks/turn-runtime/config.json`, read again when it changes:

```json
{
  "mode": "dry-run",
  "only_bots": ["grokky"],
  "allowed_orgs": ["aeaa01a9-7251-4fa6-b7c3-e525175d0cfb"],
  "bots": { "tidey": [{"profile": "tidey"}, {"profile": "tidey-code"}], "ranky": [{"profile": "ranky-main"}] }
}
```

- `mode`: `dry-run` logs what it would send and sends nothing; `live` sends. `only_bots`: a list, or `"*"`.
- `bots`: bot -> profiles in order, with optional `alias` (default: the profile name, and for `ranky` `ranky`).
  A bot that is not in `bots` sends nothing. All 21 Bytestream Labs bots are in the example.
- A profile is used only when its `orgId` in `~/.atoll/config.json` is in `allowed_orgs`. So VMG bots are
  skipped twice: not in `bots`, org not allowed. Adding VMG later is a config change only.
- The key is read from `~/.atoll/config.json` at send time, goes only into the `Authorization` header, and is
  never logged, stored or passed as an argument. Base URL: the profile's `baseUrl`, else
  `https://atollhq.com`; https only, except loopback. Never follow a redirect.

Two profiles (tidey): the remembered owner of the thread; else the candidate named by `--profile <name>` in
the thread's first message (read locally, never sent or logged); else the owner of the parent thread; else
the first. A 403 tries the next one and remembers who was accepted. All refused: drop the thread's events
and do not try that thread again for 6 hours.

## Sending

A few worker threads, one event at a time per thread (strict order), 5 s timeout. Polling never waits.
- 2xx: done. 400 `INVALID_AGENT_EVENT` naming `runtime`: once more without `runtime`, same `event_id`.
- No answer, 408, 429, 5xx: retry with backoff 2 s to 5 min, with jitter, `Retry-After` respected.
- 401 or no key: pause that profile for 15 minutes. 403: see above. Other 4xx: log and drop.
- Outbox at most 5000 events. Events of a turn whose start was never accepted expire after 24 h, all of them
  together. The end of an accepted start is kept for 7 days.
- Log: one line per event (time, bot, kind, short hash of the thread, tool, model, status word, HTTP code),
  1 MB, 3 files. Never a path, title, text or key.

## On, off

- `turn-runtime.sh off`: stop and disable the service, then `turn_runtime.py --close-open` sends an `idle` end
  for each turn that Atoll believes is open (20 s at most), so no run stays `running` and no thread is
  flagged as stalled. Works also when Atoll is down: the events stay in the outbox for the next `on`.
- `turn-runtime.sh on`: start and enable. A turn that is still active gets a new start with the same `turn_id`.
- Unit: `Restart=always`, `RestartSec=10`, `Nice=10`, `MemoryMax=200M`, `CPUQuota=25%`, `NoNewPrivileges=yes`,
  no dependency on `t3code.service`. A lock file stops a second copy.

## Known limits

- A turn of more than 60 minutes with no event is flagged `stalled` in Atoll until it ends. That is Atoll's
  rule. The flag sends nothing and moves no run.
- A run on another machine (T3 `remote` sub-agents) is not reported here.

## Tests

Start, end, mid-turn model change, `auto`, `auto` then a real model, Antigravity suffix, steering restart,
sub-agent parent, provider-native sub-agent, run shorter than a poll, late marker, no bot, 400 retry without
runtime, 403 owner fallback and memory, both refused, 401 pause, Atoll down then up in order, restart in the
middle of a turn, end during downtime, first start without history, interrupted / failed / cancelled /
deleted run, cancelled before start, each status word, stale status file, VMG skipped (not listed; listed but
org not allowed), dry-run sends nothing, off closes open turns, T3 database locked or missing, exact key set
of the body, no title / path / branch / text / key in body, log or state, key not in the process arguments.
