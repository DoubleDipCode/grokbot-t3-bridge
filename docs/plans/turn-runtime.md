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
- Each poll: (a) active runs through the recovery index; (b) tracked runs that left the active set, by primary
  key; (c) model and driver of tracked runs; (d) provider-native sub-agents of threads with a tracked run, by
  `thread_id` and `started_at >= run start`, tracked until their own terminal status.
- No cursor over new rows: a turn that ended before it was seen can have no run to report to (see the run
  gate), so only active runs are new. That also means no history on the first start.
- Any sqlite error: log once per minute, reopen later with backoff. A new inode also reopens.
- A finished run is remembered for 7 days and never reported again.

## Own state

`state.sqlite` (mode 600, WAL) next to the service: `meta` (last error), `turns` (run key, thread, parent,
ancestors, bot, phase, reported tool/model, event count), `starts` (what Atoll has or may have of a start: run,
profile, event ids), `threads` (last seq, owner profile), `outbox` (events waiting), `sends` and `pauses`
(limits that a restart must respect).
One transaction covers "turn changed" and "event queued", so a crash neither repeats nor loses an event.
Event ids are UUIDv5 of (run key, event number), so a resend of the same event has the same id.

## The run gate

For a thread that is linked to a task and has no run, a turn event CREATES an Atoll run, also with
`deliver: false`. That blocks the task for every agent. The service must never cause a run to be created.

1. **Main thread:** send only while the thread's own run is active. Read
   `GET {base}/api/orgs/{org}/executions?active=true&limit=100&offset=N`, all pages up to `total`. (No
   `agent_member_id`: Atoll takes only a member UUID there, and an agent key already lists its own runs.)
   Active = an item with `routing.harness` `t3`, `routing.thread_id` the thread, state
   `assigned|running|waiting|needs_human`, and **made for the thread**: `harness_kind` `t3` and
   `external_run_id` the thread id. That closes the race between the read and the POST: when the agent closes
   such a run in between, Atoll finds the same row by `(harness_kind, external_run_id)` and refuses with
   `execution_thread_closed`. A run that holds the thread by its routing alone counts as no run (starts, model
   changes and ends): once closed Atoll forgets it and makes a new one.
2. **No run:** queue and send nothing, keep the turn tracked, look again every 15 s while it is active. When
   the run appears, send `turn_started` with T3's real start time, the same `turn_id` and the model that runs
   now. A turn that ends before a run was seen sends nothing at all.
3. **Sub-agent** (relationship `subagent`, also provider-native): send when an ancestor (up to 5 levels) has
   an active run AND the child has no task link of its own: `GET .../agent-threads?thread_id=<child>` with the
   same profile returns no row, or rows with `issue_id` null. The ancestor's run may hold it by routing alone:
   the child's event is unlinked, so nothing can be created. A linked child needs its own run, made for it.
   "No task link" is read afresh for every send (never cached), as the last read before the POST, and counts for
   2 s at the POST; older, the event waits and is asked about again. Always send `thread.parent_id`, never an
   issue.
4. **Before each send** (also a retry, a replay and `--close-open`) what was read is at most 10 s old. Gate
   closed for a `turn_started`: drop it and mark the turn not started, so that it can start again.
5. **Posted without an answer.** Before a `turn_started` is posted it is written down (run, profile, event
   id, time of the first POST), in the transaction that counts the post. A lost answer or a crash then leaves
   the start on record, also when it is dropped later. Whether Atoll has it is decided by the report (rule 6).
6. **`turn_ended`:** only for a turn with a start on record. Accepted start and the thread's own run active:
   send. A start without an answer is first looked up in the report, whatever the run does. For a closed run,
   send once only when all of this holds, each read afresh:
   - the run of the start is closed (`cancelled`, `succeeded` or `failed`) and made for the thread
     (`GET .../executions/<id>`);
   - Atoll's event report, read after that,
     `GET .../agent-events/report?since=<first POST of the start - 5 min>&limit=999`, has the turn's start with
     this `thread_id`. It lists every event of the agent, oldest `received_at` first, with its stored
     `transition`. While `truncated`, read on from the last row's `received_at` (inclusive, repeats dropped by
     `event_id`), at most 10 pages; no progress or more pages = unknown. A whole report without the start:
     Atoll never recorded it, no end;
   - one of our rows of the thread has a `transition` that is not null and not `stale`: it became the thread's
     current event, so a late replay of an older event can no longer close a run. Else no end;
   - no row of the thread has `transition` `applied_succeeded` or `applied_failed`: an event closed a run, and
     Atoll would open a new one. A row of another sender with `transition` null is not applied yet: unknown,
     ask again. Other rows (approval, sweep, waiting, unchanged, refused) do not matter.

   An agent key sees its own agent's events, which are the only ones that can close its run. A start whose turn
   another sender's `done` or `failed` closed needs no end from here. A 202 or a 409 `EXECUTION_THREAD_CLOSED`
   is the normal answer to an end for a closed run: no retry. That rule is about Atoll's refusal. After an
   outage (no answer, 5xx) the same `event_id` is sent again, and the gate runs again first. Sub-agent end:
   send when the child still has no task link, whatever the parent's run does.
7. **Unknown = nothing.** A failed, partial or unparsable read keeps the event; it is checked later with
   backoff until the normal expiry. Never guess.
8. **Profile** (tidey): the one whose active run has the thread or the ancestor. The message text is not read.
   The 403 fallback and the owner memory stay.
9. **Reads:** at most 30 a minute per profile, shared by all threads; none for a profile with no open turn and
   no queued event. 429 pauses the profile.
10. **dry-run** does the same reads and logs the decision (`would-send`, `skip no-run`, `skip unknown`), never a
    POST. For a closed run it always logs `skip no-run` for the end: Atoll has no event of this service.
11. **Order:** strict per thread, `turn_started` first, `seq` always higher.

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

An execution that ends in Atoll can make its task eligible for an outbound heartbeat, which wakes a bot.
So these events never finish a run: `turn_ended` sends only `waiting`, `milestone` or `idle`, never `done`,
`failed` or `needs_input`, and never a note. The agent closes its own run, as today. The function that builds
the body refuses any other status and sends `idle`.

| Case | Sent |
| --- | --- |
| run `completed`, `.t3-status` written during this run, word `milestone`, `idle`, `waiting` | that word |
| the same, word `done`, `failed`, `needs_input` | `waiting` |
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
so look again every poll for 2 minutes, then every 30 s while the run is active. The late start keeps T3's
real start time.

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

Two profiles (tidey): the run gate picks the one whose run has the thread; the remembered owner of the thread,
then of its parent, is asked first. A 403 tries the next one that has a run, and remembers who was accepted.
None left: drop the thread's events and do not try that thread again for 6 hours.

## Sending

A few worker threads, one job at a time per thread (strict order), 5 s timeout. Polling never waits.
- At most 20 requests a minute per profile (Atoll allows 60 writes a minute per key, shared with the bot's
  CLI). The rest waits in the outbox, in order.
- 2xx: done. 400 `INVALID_AGENT_EVENT` naming `runtime`: once more without `runtime`, same `event_id`.
- No answer, 408, 5xx: retry with backoff 2 s to 5 min, with jitter, `Retry-After` respected.
- 429: pause that whole profile for `Retry-After` (60 s without one).
- 401 or no key: pause that profile for 15 minutes. 403: see above. Other 4xx: log and drop.
- Outbox at most 5000 events. Events of a turn whose start was never posted expire after 24 h, all of them
  together, and go first when the outbox is full. Once a start was posted, its events are kept for 7 days.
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

The fake Atoll keeps runs and thread links, and a test fails when it accepts an event that a real Atoll would
answer by creating a run.

Start, end, mid-turn model change, `auto`, `auto` then a real model, Antigravity suffix, steering restart,
sub-agent parent, provider-native sub-agent, turn that ended before it was seen, late marker, no bot, 400 retry
without runtime, 403 owner fallback and memory, both refused, 401 pause, 429 pause, 20 events a minute, Atoll
down then up in order, restart in the middle of a turn, end during downtime, first start without history,
interrupted / failed / cancelled / deleted run, cancelled before start, each status word, stale status file,
VMG skipped (not listed; listed but org not allowed), dry-run sends no POST, off closes open turns, T3 database
locked or missing, exact key set of the body, no title / path / branch / text / key in body, log or state, key
not in the process arguments.

Run gate: no run = no event; run registered mid-turn; one end for a closed run (202 and 409); an own run
closed between the read and the POST (start, model change, end); a run held by routing alone: no POST at all;
the fake serves the event report from its own events in received order; a slow `done` and a slow approval that
look older (the run is not opened again); events that close nothing; `done` after the start; an event not
applied yet = held; several report pages, more than 10, pages that do not move on; start not in a whole report;
a clock some minutes off; failed or odd report; lost response then cancelled, with and without a restart = one
end; a lost start through 25 h without Atoll; crash between POST and answer; start that never arrived or was
refused = no end; the service's own events never have a higher `seq` with an earlier time; 503 on a closed-run
end; child under a routing-only ancestor run; the sub-agent link read last and young at every send; read error,
timeout, bad JSON, incomplete page; run closed while a start waits; replay after downtime; sub-agent under an
active parent, with its own link and no run, without an active ancestor; run of another thread or without
routing; more than 100 active runs; 30 reads a minute; tidey and tidey-code by their run.

## Known limits of the run gate

- A run that holds a thread by its routing alone (made first and routed later) gets no events. Runs registered
  with `execution create --register-thread`, by an ask or by an agent event are made for the thread.
- A person can link a sub-agent thread to a task by hand between the read of its link and the POST. That event
  can then create one run. The read is the last one and at most 2 s old, but only an Atoll change can close
  this: "existing run only" on the event, checked in the same transaction.
- Between the read and the POST, only the agent's own close is harmless. When ANOTHER program sends a finishing
  event (`done`, `failed`) for the same thread within those seconds, Atoll can open a new run. Full protection
  needs an Atoll change: an event field such as "existing run only". On 2027-01-01 no other sender was active
  on the devbox (the hooks have tidey in shadow mode but no Atoll key).
- With a second sender, an event that closed a run of the thread up to 5 minutes before the turn's start also
  withholds the end of a closed run. So does a machine clock more than 5 minutes ahead of Atoll's (the report
  then starts after our start).
- Comments written before the run is registered get no label.
- A later subscription to the MCP event `execution.state_changed` would receive a push for each state change
  that these events cause (there are none on 2027-01-01).
- A run that the agent forgets to close stays `waiting`.
