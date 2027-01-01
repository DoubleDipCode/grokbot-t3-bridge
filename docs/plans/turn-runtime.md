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
- No cursor over new rows: only active runs are new, so a turn that starts and ends between two polls is not
  reported. That also means no history on the first start.
- Any sqlite error: log once per minute, reopen later with backoff. A new inode also reopens.
- A finished run is remembered for 7 days and never reported again.

## Own state

`state.sqlite` (mode 600, WAL) next to the service: `meta` (last error), `turns` (run key, thread, parent,
ancestors, bot, phase, reported tool/model, event count), `posted` (a start that Atoll has or may have: profile,
accepted, POSTs without an answer), `threads` (last seq, owner profile), `outbox` (events waiting), `sends` and
`pauses` (limits that a restart must respect). The first version's `starts` table is moved into `posted` when
the file is opened.
One transaction covers "turn changed" and "event queued", so a crash neither repeats nor loses an event.
Event ids are UUIDv5 of (run key, event number), so a resend of the same event has the same id.

## No run state changes

Found in the live test: the events moved runs between `running` and `waiting`. Each run change raises a
workspace-wide counter in Atoll (`outbound_heartbeat_revisions`, a trigger on `agent_executions`), and a
heartbeat wake of any bot that is being sent at that moment is dropped (`outbound_heartbeat_stale`). A start
can also change a run that the agent itself set to `waiting`, or move `assigned` to `running`; then the agent's
own `execution transition --expected-state-version N` fails. So these events change NO run state and create no
run.

What Atoll does with a turn event (`apply_agent_event_transition`):

| Event | On a linked thread |
| --- | --- |
| `turn_ended`, word `ended` | No target state: `unlinked`, `stale` or `no_mapping`, decided before any run is read or made. The event is stored, its label recorded, and the turn closed (no `stalled` flag) |
| `turn_started`, run `running` | `unchanged` |
| `turn_started`, run `assigned` or `waiting` | Moves the run to `running` |
| `turn_started`, no active run | Can CREATE a run, which blocks the task for every agent |
| any, thread without a task link | `unlinked`, no run touched |

1. **End.** The status is always `ended`; the function that builds the body can write nothing else. No status
   file is read. An end needs no check of any run: send the end of every turn whose start was posted and not
   definitely refused (accepted, or a POST without an answer), also after the agent closed its run, from
   `--close-open` and from a replay.
2. **Start, main thread** (and a sub-agent with its own task link): post only while its own run is `running`.
   Own = made for the thread (`harness_kind` `t3`, `external_run_id` = `routing.thread_id` = the thread), so
   that a close by the agent just after the read is refused and creates nothing. For `assigned`, `waiting`,
   `needs_human`: post nothing, keep the turn, look again every 15 s, log `hold run-<state>` once per change.
   When the run is `running`, post the start with T3's real start time.
   - The list `GET .../executions?active=true&limit=100&offset=N` (all pages; 10 s cache) only says where to
     look. Just before the POST the run is read by itself (`GET .../executions/<id>`); that answer counts for
     2 s. Older: wait and ask again.
3. **End alone.** The turn ends and no start was posted: when the thread's own run is active in any state (read
   afresh), post one `turn_ended` with `runtime`. Closed before, or no run: nothing. Unknown: keep and ask
   again, normal expiry.
4. **Model change:** one more `turn_started` only under rule 2. While the run is not `running` the change is
   dropped; the end carries the model. A start that was never posted is covered by rule 3.
5. **Sub-agent without a task link:** start and end with `parent_id` while an ancestor (up to 5 levels) has an
   active run, in any state and of any kind. Atoll answers `unlinked`. The link
   (`GET .../agent-threads?thread_id=<child>`) is read afresh as the last read before every start and counts
   for 2 s. The end needs no check.
6. **`on` after `off`** in a running turn: a new start only under rules 2 or 5.
7. **Unknown = no start.** A failed, partial or unparsable read keeps the event; it is checked later with
   backoff until the normal expiry.
8. **Reads:** at most 30 a minute per profile, shared by all threads; none for a profile with no open turn and
   no queued event. 429 pauses the profile.
9. **dry-run** does the same reads and logs the decision (`would-send`, `skip no-run`, `hold run-<state>`,
   `skip unknown`), never a POST.
10. **Order:** strict per thread, `turn_started` first, `seq` always higher.

## Events

`{event_id, kind, alias, harness: "t3", thread: {id, parent_id?}, status?, occurred_at, seq, deliver: false,
runtime: {tool, model, turn_id}}`. `status` is `ended`, only on `turn_ended`. Nothing else. Build the body from a fixed allow-list in one function.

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

## Which bot, which key

Bot of a thread, first match: marker in its `worktreePath` (`.t3-callback`, then `.atoll` /
`.atoll/marker.json` `agent`), the registry row by thread id in `~/.grokbot-hooks/threads.sqlite`
(read-only), then the same two for each parent (6 levels, cycle safe), then the marker in the project's
`workspace_root`. None: send nothing. The marker is often written some seconds after the first turn starts,
so look again every poll for 2 minutes, then every 30 s while the run is active, and once more at its end. The
late start keeps T3's real start time.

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

Two profiles (tidey): a start goes with the one whose run has the thread; the remembered owner of the thread,
then of its parent, is asked first. Its end goes with the profile that posted it. A 403 tries the next one, and
the one that was accepted is remembered. None left: drop the thread's events and do not try that thread again
for 6 hours.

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
- Log: one line per event (time, bot, kind, short hash of the thread, tool, model, result), 1 MB, 3 files. Never a path, title, text or key.

## On, off

- `turn-runtime.sh off`: stop and disable the service, then `turn_runtime.py --close-open` sends the end of
  each turn that has a start in Atoll (20 s at most), so no turn is left open and no thread is flagged as
  stalled. A held turn has no start: nothing is sent for it. Works also when Atoll is down: the events stay in the outbox for the next `on`.
- `turn-runtime.sh on`: start and enable. A turn that is still active gets a new start with the same `turn_id`.
- Unit: `Restart=always`, `RestartSec=10`, `Nice=10`, `MemoryMax=200M`, `CPUQuota=25%`, `NoNewPrivileges=yes`,
  no dependency on `t3code.service`. A lock file stops a second copy.

## Known limits

- **A start can still change a run in one case:** the run leaves `running` in the up to 2 s between our read and
  the POST (the agent sets `waiting`). The start then moves it back to `running`. It cannot be closed on this
  side. In the same moment a start can also create a run, only when another program's event closes the run or a
  person links a sub-agent thread by hand. On 2027-01-01 no other sender was active on the devbox (the hooks
  have tidey in shadow mode but no Atoll key).
- A comment gets a label only while a start is out for its thread (`agent_thread_work_label` looks at the
  thread's newest turn event, not at the run state). While a start is held, and before a run is registered,
  comments get none; the turn is still listed on the run. Agents that leave their run on `assigned` get no
  comment labels, so they should set it to `running`.
- Atoll shows such a thread between turns with its own status `ended`, which its thread list names "No status".
- A run that holds a thread by its routing alone (made first and routed later) gets no events. Runs registered
  with `execution create --register-thread`, by an ask or by an agent event are made for the thread.
- A subscriber of the MCP event `agent.turn_ended` receives each end of a linked thread.
- A turn of more than 60 minutes with no event is flagged `stalled` in Atoll until it ends. That is Atoll's
  rule. The flag sends nothing and moves no run.
- A run on another machine (T3 `remote` sub-agents) is not reported here.

## Tests

The fake Atoll keeps runs, thread links and thread rows and has the real rules of what a turn event does to a
run. Every test fails when an event of the service changes a run state or makes a new run, and when an end has
any status but `ended`. `RemainingRace` shows the known limit.

Reporting: start, end, mid-turn model change, `auto`, `auto` then a real model, Antigravity suffix, steering
restart, sub-agent parent, provider-native sub-agent, late marker, no bot, 400 retry without runtime, 403
fallback and memory, both refused, 401 pause, 429 pause, 20 events a minute, Atoll down then up in order,
restart in a turn, end during downtime, first start without history, every way a turn stops, VMG skipped,
dry-run sends no POST, off and on, T3 database locked or missing, exact key set of the body, nothing private in
body, log or state, key not in the process arguments, no status file opened.

Rules: each run state at a turn's start; `assigned` then `running` later; never running = one end and no start;
end after the agent closed the run (succeeded, failed, cancelled, closed by another sender's event, newer run);
off with open turns and with a held turn; lost answer then closed run = one end; refused start = no start; the
run and the link read last and young; list read again after 10 s; failed or partial reads; sub-agents (no
ancestor run, any ancestor state, grandparent, own link); 30 reads a minute; a state file of the first version.
