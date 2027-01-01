# Report the tool and model of each turn to Atoll

An optional small service for Linux with [T3 Code](t3.md). It reads T3's run records (read-only) and
sends Atoll a `turn_started` and a `turn_ended` event for each turn, with the tool and the model that
really ran. When the model changes inside a turn, Atoll gets one more `turn_started` with the same turn id.

**It changes no run in Atoll and creates none**, and only turns of a thread with a run there are reported (see
[which turns are reported](#which-turns-are-reported)).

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
| `off` | **Stops it in one command.** Then ends each turn that has a start in Atoll, so that no turn is left open |
| `status` | Mode, bots, service state, open turns, turns not started yet, events waiting, last error |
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
| `status` | Only on `turn_ended`, and always `ended` |
| `runtime` | `tool` (`claude-code`, `codex`, ...), `model`, `turn_id` |

No `.t3-status` or `.atoll-status` file is read. The agent reports its own result and closes its own run.

## Which turns are reported

The service changes no run state. A run change in Atoll can drop a heartbeat wake that is being sent to any bot
of the workspace (`outbound_heartbeat_stale`). A start can also move a run that the agent set to `waiting`, or
move `assigned` to `running`, and then the agent's own `execution transition --expected-state-version` fails.

| Case | What is sent |
| --- | --- |
| The thread's own run is `running` | Start, model changes, end |
| Its run is `assigned`, `waiting` or `needs_human` | Nothing yet (`hold run-<state>`). It looks again every 15 seconds; when the run is `running` the start goes, with the real start time |
| The turn ends and no start was sent, and its own run is still active | One `turn_ended` with tool and model |
| No run; or no start was sent and the run is closed; or the run holds the thread by routing alone | Nothing |
| The turn ends and its start was sent | Its end, also when the run is closed by then |
| Sub-agent with no task link of its own, under a parent (up to 5 levels) with an active run in any state | Start and end, with the parent thread id |
| Sub-agent with its own task link | As a main thread |
| A model change while the run is not `running` | Not sent; the end has the new model |
| A read fails or is incomplete | Nothing for now; tried again later |

**An end is harmless.** `ended` is a word that Atoll maps to no run state: the event is stored with its label and
no run is read or made. So an end needs no check.

**A start** is sent only while the thread's own run is `running`, which leaves the run as it is. "Own" means the
run was made for the thread: `harness_kind` is `t3` and `external_run_id` is the thread id. What a start rests
on (the run is `running`, or the sub-agent has no task link) is read by itself just before the send and counts
for 2 seconds. A sub-agent without a task link is `unlinked` in Atoll, so its events touch no run.

The reads are `GET .../executions?active=true`, `GET .../executions/<id>` and
`GET .../agent-threads?thread_id=<id>`, at most 30 a minute for each profile, and none when a profile has no
open turn and no waiting event. Dry-run does the same reads and logs the decision (`would-send`, `skip no-run`,
`hold run-<state>`, `skip unknown`), without any POST.

## What it never sends

Titles, messages, prompts, status notes, paths, branch names, host names, issue keys or keys. The log and
the state file hold no paths, titles, text or keys.

The key comes from `~/.atoll/config.json` when an event is sent. It goes only into the `Authorization`
header, over https (plain http only to this machine), and redirects are not followed. No message or prompt
text is read, and no status file.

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
thread is used. When Atoll answers 403 (another agent owns the thread), the next one is tried and remembered.

### Adding another organisation (VMG)

The example config lists only the Bytestream Labs bots and organization, so VMG bots are skipped twice. To
add them, add the organization id to `allowed_orgs`, add each bot to `bots` with its profile, and add it to
`only_bots` (unless that is `"*"`). No code change.

## Delivery

Events wait in a local outbox, in order for each thread, until Atoll takes them. At most 20 events a minute
go out for each profile, because Atoll allows 60 writes a minute for a key and the bot's own CLI shares it.
After a 429 the whole profile waits for `Retry-After`; after a 401, or with no key, it waits 15 minutes.
Other failures are retried with a backoff from 2 seconds to 5 minutes, with the same event id; a start only
after a new look at the run.

## Limits

- **A start can still change a run in one case.** When the run leaves `running` in the up to 2 seconds between
  the read and the send (the agent sets `waiting`), the start moves it back to `running`. This cannot be closed
  on this side. In the same moment a start can also create a run, and only when another program's event closes
  the run or a person links a sub-agent thread to a task by hand. The [hooks](hooks.md) are such a program when
  a bot is in [shadow or live mode](atoll.md) and an Atoll key is stored; on 2027-01-01 none was on the devbox.
- A comment gets a label only while a start is out for its thread. Comments written while the start is held (the
  run is not `running`), or before the run is registered, get none; the turn is still listed on the run with its
  tool and model. Agents that leave their run on `assigned` get no comment labels: set the run to `running`.
- Atoll shows such a thread between turns with its own status `ended`, which its thread list names "No status".
- A run that holds a thread by its routing alone (made first and routed later) gets no events. Runs registered
  with `execution create --register-thread`, by an ask or by an agent event are made for the thread.
- A subscriber of the MCP event `agent.turn_ended` receives each end of a thread that is linked to a task.
- A turn of more than 60 minutes with no event is flagged `stalled` in Atoll until it ends. That is
  Atoll's rule. The flag sends nothing and moves no run.
- A run on another machine (T3 `remote` sub-agents) is not reported.
- It reads T3's internal database (tested with T3 0.1.18), which is not a public interface. If a T3 update
  changes it, the log shows `poll-error` and nothing is sent until the program is updated.
- The outbox holds at most 5000 events. Events of a turn whose start was never sent are dropped after 24
  hours, and first when the outbox is full. Once a start was sent, they are kept for 7 days.
- `off` works for 20 seconds at most. Ends that did not go out (Atoll down, or more than 20 for one
  profile) stay in the outbox until the next `on`. The same holds for events queued before a change from
  `live` to `dry-run`: they go out when the mode is `live` again.
