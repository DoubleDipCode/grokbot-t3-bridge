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
| The thread has an active run | Start, model changes, end |
| No run yet | Nothing. It looks again every 15 seconds; a run registered mid-turn gets the start with the real start time |
| The turn ends before a run is seen | Nothing at all |
| Sub-agent with no task link of its own, under a parent (up to 5 levels) with a run | Start and end, with the parent thread id |
| Sub-agent with its own task link | As a main thread: only with its own run |
| The run was closed during the turn | One end, only when Atoll is certain to refuse it: a run made for this thread that was cancelled, or that was closed without an event. Else nothing |
| A read fails or is incomplete | Nothing for now; tried again later |

Atoll opens a new run for an event that follows a run which a hook's `done` or `failed` closed, and for a run
that holds the thread only through its routing. Those ends are therefore not sent.

The reads are `GET .../executions?active=true`, `GET .../executions/<id>` and `GET .../agent-threads`, at
most 30 a minute for each profile, and none when a profile has no open turn and no waiting event. What was
read is at most 10 seconds old when an event goes out. Dry-run does the same reads and logs the decision
(`would-send`, `skip no-run`, `skip unknown`), without any POST.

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
Other failures are retried with a backoff from 2 seconds to 5 minutes.

## Limits

- Comments written before the run is registered get no label.
- A run that the agent forgets to close stays `waiting`.
- A later subscription to the MCP event `execution.state_changed` would receive a push for each state change
  that these events cause (there are none on 2027-01-01).
- A run that closes in the seconds between the read and the send can still be followed by a new run: Atoll
  has no "only if a run exists" field on an event.
- A turn of more than 60 minutes with no event is flagged `stalled` in Atoll until it ends. That is
  Atoll's rule. The flag sends nothing and moves no run.
- A run on another machine (T3 `remote` sub-agents) is not reported.
- It reads T3's internal database (tested with T3 0.1.18), which is not a public interface. If a T3 update
  changes it, the log shows `poll-error` and nothing is sent until the program is updated.
- The outbox holds at most 5000 events. Events of a turn whose start Atoll never took are dropped after 24
  hours; others after 7 days.
- `off` works for 20 seconds at most. Ends that did not go out (Atoll down, or more than 20 for one
  profile) stay in the outbox until the next `on`. The same holds for events queued before a change from
  `live` to `dry-run`: they go out when the mode is `live` again.
