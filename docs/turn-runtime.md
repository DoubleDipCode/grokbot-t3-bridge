# Report the tool and model of each turn to Atoll

An optional small service for Linux with [T3 Code](t3.md). It reads T3's run records (read-only) and
sends Atoll a `turn_started` and a `turn_ended` event for each turn, with the tool and the model that
really ran. When the model changes inside a turn, Atoll gets one more `turn_started` with the same turn id.

Only turns of a thread that has a run in Atoll are reported (see [the run gate](#the-run-gate)).

It is separate from the [hooks](hooks.md): it does not change `notify.sh`, the callbacks or
`~/.grokbot-hooks/config`, and it wakes no bot (`deliver` is always `false`).

## Install and turn on

```bash
./turn-runtime/turn-runtime.sh install          # copies the files; starts nothing
~/.grokbot-hooks/turn-runtime/turn-runtime.sh on
```

It needs `python3` (3.12), a systemd user session and the profiles of your bots in `~/.atoll/config.json`.
A new install is in **dry-run** for one bot: it only logs what it would send. Check the log, then set
`"mode": "live"` in `config.json`.

| Command | What it does |
| --- | --- |
| `install` | Copies the program to `~/.grokbot-hooks/turn-runtime/`, creates `config.json` if there is none, writes the systemd unit |
| `on` | Starts and enables the service (restarts it when it runs already) |
| `off` | **Stops it in one command.** Then ends each turn that Atoll believes is open, so that none stays `running` |
| `status` | Mode, bots, service state, open turns, events waiting, last error |
| `log` | The last 50 log lines (`log -f` follows) |
| `uninstall` | `off`, then removes the unit and the program. `--purge` also removes config, state and log |

All commands are safe to repeat. After `git pull`, run `install` and `on` again.

## What it sends

Only these fields, built in one place from a fixed list:

| Field | Value |
| --- | --- |
| `event_id` | The same again when an event is sent again |
| `kind` | `turn_started` or `turn_ended` |
| `alias`, `harness` | The bot, and `t3` |
| `thread` | The T3 thread id, and the parent thread id of a sub-agent |
| `occurred_at`, `seq` | T3's start and end time, and the order within the thread |
| `deliver` | Always `false` |
| `status` | Only on `turn_ended`: `waiting`, `milestone` or `idle` |
| `runtime` | `tool` (`claude-code`, `codex`, ...), `model`, `turn_id` |

**It never finishes a run.** A finished execution in Atoll can make its task eligible for a heartbeat,
which wakes a bot. So `done`, `failed` and `needs_input` are never sent, and no note. The agent closes its
own run and makes its own ask, as before. `milestone`, `idle` and `waiting` come from the `.t3-status` (or
`.atoll-status`) file when it was written during the turn; `done`, `failed` and `needs_input` become
`waiting`; everything else is `idle`.

## The run gate

For a thread that is linked to a task and has no run, a turn event makes Atoll **create** a run, even with
`deliver: false`, and that run blocks the task for every agent. So the service asks Atoll first, and sends
nothing when it does not know.

| Case | What is sent |
| --- | --- |
| The thread has an active run that was made for it | Start, model changes, end |
| Its run holds it by routing alone | Nothing |
| No run yet | Nothing. It looks again every 15 seconds; a run registered mid-turn gets the start with the real start time |
| The turn ends before a run is seen | Nothing at all |
| Sub-agent with no task link of its own, under a parent (up to 5 levels) with any run | Start and end, with the parent thread id |
| Sub-agent with its own task link | As a main thread: only with its own run |
| The run was closed during the turn | One end, only when the run was made for the thread, the thread's newest event in Atoll is still one of this service and Atoll took no other status since. Else nothing |
| A start got no answer (network, 5xx, a crash) | Its end only when Atoll shows that start as the thread's newest event |
| A read fails or is incomplete | Nothing for now; tried again later |

**Made for the thread** means `harness_kind` is `t3` and `external_run_id` is the thread id. Atoll finds such a
run again after it is closed and refuses the event, so a close by the agent between the read and the send does
no harm. A run that holds a thread by its routing alone is forgotten once closed, and the next event would make
a new one. After a run that another program's `done` or `failed` closed, Atoll also opens a new run; so the
end is not sent when such an event is newer than ours.

Whether a sub-agent has a task link is read again before every send, and that answer counts for 2 seconds.

The reads are `GET .../executions?active=true`, `GET .../executions/<id>` and
`GET .../agent-threads?thread_id=<id>`, at most 30 a minute for each profile, and none when a profile has no
open turn and no waiting event. What was read is at most 10 seconds old when an event goes out. Dry-run does
the same reads and logs the decision (`would-send`, `skip no-run`, `skip unknown`), without any POST. One
difference: for a run that is closed, dry-run always shows `skip no-run` for the end, because Atoll has no
event of this service to find.

## What it never sends

Titles, messages, prompts, status notes, paths, branch names, host names, issue keys or keys. The log and
the state file hold no paths, titles, text or keys.

The key comes from `~/.atoll/config.json` when an event is sent. It goes only into the `Authorization`
header, over https (plain http only to this machine), and redirects are not followed. No message or prompt
text is read.

## Config

`~/.grokbot-hooks/turn-runtime/config.json`. A change takes effect at once. A file with an error is
ignored: the last good one stays.

```json
{
  "mode": "dry-run",
  "only_bots": ["grokky"],
  "allowed_orgs": ["<organization id>"],
  "bots": { "tidey": [{"profile": "tidey"}, {"profile": "tidey-code"}] }
}
```

| Key | Meaning |
| --- | --- |
| `mode` | `live` sends. Anything else is `dry-run` |
| `only_bots` | A list of bots, or `"*"` for every bot in `bots` |
| `allowed_orgs` | A profile is used only when its `orgId` is in this list |
| `bots` | Bot -> profiles of `~/.atoll/config.json`, tried in order. `alias` is optional (default: the profile name; `ranky` for the bot `ranky`) |
| `poll_seconds` | How often to look at T3 (default 1) |

A thread's bot is found from its worktree marker (`.t3-callback` or `.atoll`), then the hooks' thread
registry, then the same for its parent threads, then the marker in the project folder. With no bot, or a
bot that is not in `bots`, nothing is sent. When a bot has two profiles (tidey), the one whose run has the
thread is used. When Atoll answers 403 (another agent owns the thread), the next one with a run is tried and
remembered.

### Adding another organisation (VMG)

The example config lists only the Bytestream Labs bots and organization, so VMG bots are skipped twice. To
add them, add the organization id to `allowed_orgs`, add each bot to `bots` with its profile, and add it to
`only_bots` (unless that is `"*"`). No code change.

## Delivery

Events wait in a local outbox, in order for each thread, until Atoll takes them. At most 20 events a minute
go out for each profile, because Atoll allows 60 writes a minute for a key and the bot's own CLI shares it.
After a 429 the whole profile waits for `Retry-After`; after a 401, or with no key, it waits 15 minutes.
Other failures are retried with a backoff from 2 seconds to 5 minutes, with the same event id and after a new
look at the run.

## Limits

- A run that holds a thread by its routing alone (made first and routed later) gets no events. Runs
  registered with `execution create --register-thread`, by an ask or by an agent event are made for the thread.
- A person can link a sub-agent thread to a task by hand at the moment its event is sent. That can create one
  run. The service looks at the link just before it sends, but only an Atoll change can close this: a field such
  as "existing run only" on the event, checked in the same transaction.
- When **another program** sends a finishing event (`done`, `failed`) for the same thread within the seconds
  between the read and the send, Atoll can open a new run. Full protection needs an Atoll change: an event
  field such as "existing run only". The [hooks](hooks.md) are such a program when a bot is in
  [shadow or live mode](atoll.md) and an Atoll key is stored; on 2027-01-01 none was on the devbox.
- With a second sender an end can be held back: its event came after ours. When that event did not end the
  turn (an approval ping, for example), Atoll then shows the thread as `stalled` after 60 minutes, until its
  next turn. Rarely an end is also held back because nothing can be shown (the thread was moved to another
  task, or its run cannot be read).
- Comments written before the run is registered get no label.
- A run that the agent forgets to close stays `waiting`.
- A later subscription to the MCP event `execution.state_changed` would receive a push for each state change
  that these events cause (there are none on 2027-01-01).
- A turn of more than 60 minutes with no event is flagged `stalled` in Atoll until it ends. That is
  Atoll's rule. The flag sends nothing and moves no run.
- A run on another machine (T3 `remote` sub-agents) is not reported.
- It reads T3's internal database (tested with T3 0.1.18), which is not a public interface. If a T3 update
  changes it, the log shows `poll-error` and nothing is sent until the program is updated.
- The outbox holds at most 5000 events. Events of a turn whose start Atoll cannot have (never sent, or
  refused) are dropped after 24 hours, and first when the outbox is full. Others are kept for 7 days, also
  when a start got no answer.
- `off` works for 20 seconds at most. Ends that did not go out (Atoll down, or more than 20 for one
  profile) stay in the outbox until the next `on`. The same holds for events queued before a change from
  `live` to `dry-run`: they go out when the mode is `live` again.
