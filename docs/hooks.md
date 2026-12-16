# Turn-end hooks

## Why a hook and not "curl when you're done"

You could put "when you finish, curl this URL" in the brief instead. That has three problems:

- The agent forgets, or stops early on an error, and nothing is sent.
- The webhook URL and key would have to be in the brief, which means in the thread, the transcript and maybe the logs.
- Every brief has to repeat the instructions correctly.

A `Stop` hook is run by the harness at the end of every turn, whether the agent remembers or not. The secret stays in a file on the machine. The agent's only job is to write a one-line status to a file, and if it skips that, the payload says `turn_ended_no_status` and the bot reads the thread.

See [Claude Code](claude-code.md) or [Codex CLI](codex-cli.md) for standalone use.
Registration and stdin fields were checked on 2026-11-01 against the
[Claude hooks reference](https://code.claude.com/docs/en/hooks) and
[Codex hooks reference](https://developers.openai.com/codex/hooks).

## Codex

Codex reads hooks from `~/.codex/hooks.json`. `install.sh` adds this entry (with `$HOME` expanded to an absolute path):

```json
{
  "hooks": {
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "$HOME/.grokbot-hooks/notify.sh codex",
            "timeout": 15,
            "statusMessage": "Notifying Grok Bot"
          }
        ]
      }
    ]
  }
}
```

Two things to know:

1. **Codex only runs hooks you have trusted.** After installing, or after any change to the hook, run `codex`, type `/hooks`, and trust it.
2. **Running sessions keep the hook set they started with.** Threads that were already open will not pick up the new hook. Start a fresh thread to test.

`install.sh` also adds `PermissionRequest` with `notify.sh codex-permission` and `UserPromptSubmit` with `notify.sh codex-start`; trust both in `/hooks` too (for every Codex home you use, e.g. plain `codex` and `CODEX_HOME=~/.codex-t3/proxy codex`; `install.sh` only writes `~/.codex/hooks.json`). See [Approval-prompt pings](#approval-prompt-pings) and [Turn-start hook](#turn-start-hook).

Codex passes `last_assistant_message` on stdin, so the payload includes the agent's last message.

## Claude Code

Claude Code reads hooks from `~/.claude/settings.json`. `install.sh` adds:

```json
{
  "hooks": {
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "$HOME/.grokbot-hooks/notify.sh claude",
            "timeout": 15
          }
        ]
      }
    ]
  }
}
```

`install.sh` also adds the `Notification` event (command `notify.sh claude-notify`) and the `UserPromptSubmit` event (command `notify.sh claude-start`, see [Turn-start hook](#turn-start-hook)) and writes all three entries to every Claude config dir it finds: `~/.claude`, `$CLAUDE_CONFIG_DIR` when set, and every other `~/.claude-*` directory that contains a `settings.json` (for example one per provider, each launched with its own `CLAUDE_CONFIG_DIR`). To name other dirs, or to replace the list, set `GROKBOT_EXTRA_CLAUDE_DIRS` or `GROKBOT_CLAUDE_DIRS` in the environment or in `~/.grokbot-hooks/config` (see the [README](../README.md#configuration)). Existing keys such as `env` are merged, never dropped or printed. See [Approval-prompt pings](#approval-prompt-pings).

`install.sh` also repairs stale or mismatched bridge hook commands (for example pointing at a removed `notify.sh` path) in place while keeping foreign handlers untouched, and removes stale duplicates when a valid entry already exists.

Review the command in `/hooks`. Claude also provides `last_assistant_message`;
older versions may omit it. This setup does not register StopFailure or interrupt hooks.

## Antigravity

Google's Antigravity CLI (`agy`) reads hooks from `<gemini dir>/config/hooks.json`. Checked against agy 1.5.25. Which gemini dir depends on how agy starts:

- **Plain `agy`:** `~/.gemini/config/hooks.json`.
- **T3 Code:** T3 runs `agy acp --gemini-dir <profile> --app-data-dir antigravity-acp` in the worktree. The profile is `${T3CODE_HOME:-~/.t3}/userdata/providers/antigravity/<hash>/`, one per Antigravity provider instance, so its hooks file is `<profile>/config/hooks.json`. T3 does not link your `~/.gemini` hooks into the profile and never overwrites that file. Each profile therefore needs its own entry. `install.sh` writes to `~/.gemini` (when it exists) and to every profile dir it finds. **Run `./install.sh` again after you add a new Antigravity provider in T3.** Until you do, the sweep logs `antigravity-hooks-missing <profile dir>` once for that profile. A running session reads the file when it starts, so a session that was already open picks the hooks up on its next session, not before.

`hooks.json` is a JSON object keyed by hook name. `install.sh` adds one key, `grokbot-t3-bridge`, and keeps every other key as it is (it backs the file up first, and checks each event on its own: a handler ending in `grokbot-hooks/notify.sh antigravity-start` under `PreInvocation`, and one ending in `grokbot-hooks/notify.sh antigravity` under `Stop`, under any hook name. A missing event is appended under `grokbot-t3-bridge`, a stale or mismatched bridge path is repaired in place while keeping foreign handlers untouched, stale duplicates alongside a valid handler are pruned, and a file that already has valid entries for both is left alone). `uninstall.sh` removes the handlers again and the key when nothing is left in it.

```json
{
  "grokbot-t3-bridge": {
    "PreInvocation": [{ "type": "command", "command": "$HOME/.grokbot-hooks/notify.sh antigravity-start", "timeout": 10 }],
    "Stop": [{ "type": "command", "command": "$HOME/.grokbot-hooks/notify.sh antigravity", "timeout": 15 }]
  }
}
```

(`$HOME` is written out as an absolute path.) The command runs through `sh -c` with the folder that holds `hooks.json` as its working directory, so the hook takes the worktree from the `cwd` field of its input, not from `$PWD`. The input is JSON on stdin with camelCase fields.

| Event | Command | What it does |
| --- | --- | --- |
| `PreInvocation` | `notify.sh antigravity-start` | Fires before every model call. Only a numeric `invocationNum` of 0 (the first call of a turn; it starts again at 0 for each user message) acts; a missing or other value is ignored: it records the turn start like `claude-start` does (see [Turn-start hook](#turn-start-hook)). Every other call returns at once, before the config is read or any file is written, because agy waits for this hook before each model call. |
| `Stop` | `notify.sh antigravity` | Fires when the turn's loop ends. Same as the Claude and Codex Stop hook, with `harness: "antigravity"`. |

Field mapping: `cwd` (else `workspacePaths[0]`, else `$PWD`) is the working directory, `conversationId` is `session_id`, `transcriptPath` is `transcript_path`. `last_message` is the `content` of the last `PLANNER_RESPONSE` line in the transcript (only the last 200 lines are read; at most 1500 bytes). When `terminationReason` is not `NO_TOOL_CALL` or `TERMINAL_STEP_TYPE` (for example `ERROR`, `USER_CANCELED`, `MAX_INVOCATIONS`), a last line `[antigravity stop: <reason>: <error, at most 200 bytes>]` is added inside the same 1500 bytes. The status word rules, dedupe, registry and Atoll are the same as for any other Stop.

**The hooks print `{}`.** agy needs a JSON object on stdout from every hook. Both modes print exactly `{}` and exit 0 on every path, including no marker, a missing hooks directory and a skipped `PreInvocation`. Nothing else goes to stdout. All other modes still print nothing.

**Never register `PreToolUse`.** agy treats a `PreToolUse` hook that prints `{}` as a denial and blocks the tool call. These hooks only use `PreInvocation` and `Stop`.

**Approvals.** agy has no approval-prompt hook, so there is no instant ping like `claude-notify`. T3 records an Antigravity approval or question as a pending request like any other provider's, and the [pending-approvals sweep](#the-pending-approvals-sweep) reports it as `stalled <N>m approval_pending <kind>` once it has waited `GROKBOT_APPROVAL_MINUTES` (default 3). That sweep has no provider filter, so it already covers Antigravity.

**The stall check** looks for a process named `agy` (next to `codex` and `claude`) with its working directory in the worktree.

If the session cannot start at all (not signed in, no quota), no hook fires. See [Failed T3 runs](#failed-t3-runs).

## Turn-start hook

Stop never fires when a harness dies mid-turn, so a worktree whose thread died on its first turn was in neither `markers.tsv` nor the registry, and one whose follow-up turn died looked `done` (never swept) or `waiting` (only the two-hour reminder). The turn-start hook fixes both.

| Harness | Event | Command |
| --- | --- | --- |
| Claude Code | `UserPromptSubmit` | `notify.sh claude-start` |
| Codex | `UserPromptSubmit` | `notify.sh codex-start` (trust it in `/hooks`; checked against codex-cli 0.166.0, which knows the event) |
| Antigravity | `PreInvocation` | `notify.sh antigravity-start` (first model call of a turn only; see [Antigravity](#antigravity)) |

Only `UserPromptSubmit` is used: it fires for every prompt, first or follow-up, whereas `SessionStart` fires once per session and misses follow-up turns. The hook prints nothing (Claude would inject stdout into the conversation; the Antigravity hook prints `{}`, which agy requires), never fails, makes no network call and sends no ping.

What it does, in a worktree with a [marker file](#marker-and-status-files):

1. Synchronously, writes the current time to `<state>/<key>.turn_started` (`<key>` is the SHA-256 of the worktree path). The Stop hook writes `<key>.turn_ended` the same way, with the time the hook fired, so the order of the two never depends on worker queueing. A turn is *open* when `turn_started > turn_ended` (both in microseconds, so a quick start and Stop still order correctly). Registry writes carry the same time, so a delayed worker never overwrites the row of a newer start or end. The transcript path the hook receives is saved too (`<key>.transcript`); the quiet-harness check counts it as activity, which a first turn needs because no Stop has recorded one yet.
2. In the background, under the sweep lock: adds the worktree to `markers.tsv` and writes the registry row: status `running`, `started_at`, harness, session, and the thread id through the usual resolver (`T3CODE_THREAD_ID`, T3 database, stored id; the `t3 thread show` check is cached for 10 minutes). Unlike a Stop, it does not start a sweep. The row keeps showing `running` through sweeps and approval pings until the status file is rewritten or the turn ends; the Stop hook sets the real status and clears `started_at`.

**The first prompt.** A thread writes `.t3-callback` with its first command, after its first prompt, so the hook finds no marker. In a T3 worktree (`T3CODE_THREAD_ID` set, or the path is under `$T3CODE_HOME/worktrees/`, default `~/.t3/worktrees/`) it saves `<state>/pending/<key>` (worktree, time, thread id, harness, session, transcript path) instead; anywhere else it does nothing. Every worker run adopts pending notes whose worktree now has a marker (turn start, markers and registry as above) and drops those whose turn already ended, or that are 24 hours old. Stop removes its worktree's note. Cost: one marker file write per prompt, no polling; the price is that a first-turn death is only noticed when some hook runs or the launchd sweep does.

**Dead turns in the sweep.** For a marked worktree with an open turn, the sweep takes the later of the turn start and the status file's mtime, and once that is `GROKBOT_STALL_MINUTES` old (default 45, also settable in `~/.grokbot-hooks/config`) it looks for a harness with the same `pgrep`/`lsof` check as below:

- **None running:** one `stalled <N>m turn_died <last status>` ping (`no_status` if there is no status file), whatever the status word is, `done` and `waiting` included. It is recorded as `<key>.turndead` (the turn start time), so each dead turn pings once, even if the status file changes later; a new turn start makes a new dead turn possible. The registry row shows `stalled`.
- **A harness is running:** nothing new. The existing rules below apply, including `approval?` and the exclusions for `done`, `failed`, `needs_input`, `idle`; `waiting` follows its own reminder. An interrupted turn (Esc fires no Stop) with the session still open is therefore not flagged.
- **The check fails** (`pgrep` or `lsof` error): no ping.

Worktrees without a recorded turn start (older installs, hooks not registered) behave exactly as before.

## Approval-prompt pings

A thread can wait for approval before its Stop hook runs. The two harnesses handle permission events differently.

| Harness | Event | Command | Fires | Sends |
| --- | --- | --- | --- | --- |
| Claude Code | `Notification` | `notify.sh claude-notify` | About 6 seconds after a permission prompt appears (`notification_type: permission_prompt`) | `needs_input approval <summary>` |
| Codex | `PermissionRequest` | `notify.sh codex-permission` | When Codex is about to ask for approval | Nothing: [local log only](#codex-permission-requests-are-local-only) |

The Claude hook sends `needs_input approval <summary>` with the usual payload. The summary fits on one line of up to 200 bytes.

- The hook sends each prompt without updating the status file or the deduplication cache.
- It looks for the marker from the hook's `cwd` up to the Git root. If the marker is gone, it checks `markers.tsv`. With neither, a delegated or agent-launched T3 thread is [routed to its parent's bot](#routing-for-marker-less-threads-and-the-pending-approvals-sweep).
- The hook starts a background process for delivery. Curl has a 10-second timeout.
- **Summary:** the command of the last `tool_use` in the transcript (`Bash: npm publish`) when it can be read, else the notification message (`Claude needs your permission to use Bash`). The transcript is only read for this one line and is never sent.

Claude `notification_type` values that count as approval or input: `permission_prompt`, `elicitation_dialog`, `elicitation_url_dialog`, `agent_needs_input`. Everything else (`idle_prompt`, `auth_success`, `quota_*`, `agent_completed`, ...) is ignored; `idle_prompt` means the turn already ended, which the Stop ping covers. Claude versions that send no type are matched on a message containing "permission".

**Codex `notify`:** Codex's `notify` setting supports only `agent-turn-complete`; `approval-requested` exists only for its built-in TUI notifications. The `PermissionRequest` hook is the only Codex event for this, and it also fires for requests that Codex's auto-review or T3 then approves itself.

### Codex permission requests are local only

Codex can fire `PermissionRequest` before T3 automatically approves an MCP tool call such as `mcp__t3_code_direct__delegate_task`. The event alone does not show that the thread needs human input.

`notify.sh codex-permission` writes one line to `notify.log` and exits with code 0 and no output.

`<time> codex-permission local-only tool=<tool name> thread=<T3CODE_THREAD_ID or none>`

The hook omits commands, arguments and working directories. It skips routing, delivery, registry updates and sweeps.

The [pending-approvals sweep](#the-pending-approvals-sweep) reports `stalled <N>m approval_pending <kind>` when T3 still shows the request as pending for at least `GROKBOT_APPROVAL_MINUTES` minutes (default 3). Stop events trigger sweeps. Schedule `notify.sh --sweep` for periods without Stop events. Codex outside T3 gets no approval alert. Setting `GROKBOT_APPROVAL_MINUTES=0`, `GROKBOT_REGISTRY=0` or `GROKBOT_T3_DB_LOOKUP=0` disables these sweep alerts.

The hook ignores the old per-bot `GROKBOT_INSTANT_APPROVAL` setting.

Checked on 2026-11-04 against the [Claude hooks reference](https://code.claude.com/docs/en/hooks) and the [Codex hooks reference](https://developers.openai.com/codex/hooks); the installed codex-cli 0.166.0 binary knows the `PermissionRequest` event.

### Stall fallback in the sweep

Hooks can miss a prompt (older harness, hook not trusted, config dir not registered). The sweep (`notify.sh --sweep`, and the background sweep each Stop event starts) has two stall pings. Both use `GROKBOT_STALL_MINUTES` (default `45`), the same age rule (newer of the status-file mtime and the last successful ping) and the same one-attempt-per-status-revision dedupe:

- **No harness running:** `stalled <N>m <original status>`, N being the real age.
- **A harness is running** in the worktree (or a subdirectory) but it has gone quiet: `stalled <N>m approval? <original status>`. Extra conditions:
  1. The status word is not `failed`, `needs_input` or `idle` (`done` and `waiting` are excluded for both variants). Those were pinged at turn end, and an idle open session is normal. So `milestone ...`, `continuing`, no status file and other words qualify.
  2. For `GROKBOT_STALL_MINUTES` none of these changed: any file in the worktree except `.git` and `node_modules` (so build output counts, which spares long builds), the git `index`, `HEAD` and `logs/HEAD`, the newest Claude session log in `~/.claude*/projects/<worktree path>/`, and the transcript path saved by the last Stop ping.

For the `approval?` variant `N` is the threshold ("at least N minutes"), because the age rule can overstate the quiet time. New activity from a running harness clears the revision's stall flag, so a second stall with the same status text pings again. A long task that writes no files and no session log for 45 minutes (a silent test run, say) can still false-positive once; raise `GROKBOT_STALL_MINUTES` for such projects. A thread blocked after a turn that wrote `done` is not flagged by `approval?`; the approval hooks cover that case, and a dead turn is covered by `turn_died`. Harness detection is the `pgrep` plus `lsof` check described in the README; if it fails, the sweep sends neither variant.

## Routing for marker-less threads and the pending-approvals sweep

On 2026-11-10 two builder threads that an orchestrator had started with `delegate_task` waited more than 30 minutes on Claude Code permission prompts and nobody was pinged. The `Notification` hook ran and was registered in the right config dir (`~/.claude-vmg`, set as `homePath` of that T3 provider), but the builders' worktrees had no marker: only the orchestrator's did. The hook logged `claude-notify no-marker <worktree>` and exited, as designed. Two changes make that case loud.

### Routing a prompt in a thread without a marker

When an approval ping finds neither a marker nor a `markers.tsv` entry, it asks T3 which thread this is and who its parent is. In order:

1. The thread: `T3CODE_THREAD_ID` from the hook's environment (Claude Code), else a lookup by worktree path (Codex).
2. The parent chain: T3 stores `lineage.parentThreadId` for every thread, and `delegate_task` sets it to the thread that called it (`relationshipToParent: "subagent"`). The hook walks up (at most 6 levels) to the first thread whose worktree has a marker or `markers.tsv` entry, or whose thread id has a row in `threads.sqlite`. That thread's bot gets the ping, with `route: "parent"` and the `sub_thread_*` and `parent_*` payload fields.
3. Fallback, for a thread an agent launched over MCP (`createdBy: agent`, `creationSource: mcp`) without a bot-owned ancestor: the bot with the newest registry row in the same T3 project, `route: "project"`. Threads you started in the T3 window or on your phone (`createdBy: user`) never use it, so your own sessions do not ping a bot.

A bot only counts when it has a webhook file (`~/.grokbot-hooks/<bot>.env`). Nothing is written to the routed worktree: no marker, no `markers.tsv` line, no registry row. `notify.log` shows `<harness> route=parent bot=<bot> sub=<id> parent=<id> <worktree>` for each routed ping, and `no-marker` when nothing matched. Only approval pings and the sweep below route this way; Stop and dead-turn handling still need the marker, because T3 already reports a delegated thread's finished turn to the thread that delegated it.

The source for both lookups is T3's own data: the database lookup the registry already uses (`orchestration_v2_projection_threads`, `payload_json.lineage`), then `t3 thread show --json` (fields `parentThreadId`, `createdBy`, `creationSource`, `projectId`, `worktreePath`). Both are T3 internals that can change; if both fail the ping falls back to `no-marker` as before. `GROKBOT_ROUTE_PARENT=0` and `GROKBOT_ROUTE_PROJECT=0` switch the two routes off.

Why not copy the marker at delegation time? Nothing in the hooks sees a delegation, and a marker written into someone else's worktree could outlive its meaning. Why not parse the delegated thread id? It carries only an opaque command id; the parent is not in it.

### The pending-approvals sweep

T3 keeps every approval prompt and question that is waiting for a human (`orchestration_v2_projection_runtime_requests`, `status = 'pending'`; `t3 thread show` reports the count as `pendingRequestCount`). On every sweep (after a Stop event or via `notify.sh --sweep`) the hooks read that table read-only and, for each request that

- has waited at least `GROKBOT_APPROVAL_MINUTES` minutes (default `3`, `0` disables alerts) and at most 48 hours,
- belongs to a thread that is not archived or deleted,
- has a bot (its own marker, else the routes above),

send one ping: status `stalled <N>m approval_pending <kind>`, `harness: "sweep"`, `thread_id` of the blocked thread, and the `route` fields. It is sent once per request (state in `state/approvals/`, keyed by a hash of the request id). For Codex this is the first approval alert. For Claude it can follow an immediate `needs_input approval` ping. A request with no bot is logged once as `sweep no-route approval thread=<id>`. A failed send, or a failed lookup of the thread or one of its ancestors (`route-lookup-failed` in the log), is tried again by later sweeps, three attempts in all; requests already handled are skipped, so a backlog drains 5 pings per run (failed lookups count toward the 5, so a dead T3 cannot hold the sweep for long; the list is read 200 requests at a time, up to 2000). A failing `t3` command sets the same five-minute breaker the registry uses. `GROKBOT_REGISTRY=0` turns the routing and this sweep off along with the rest of the thread lookups, so no thread ids or titles are sent. The sweep does not touch the status-based stall state of any worktree.

This is the safety net for prompts that no hook reported: a harness whose config dir has no hook registered, a hook that failed, or a provider that sends no event.

## Failed T3 runs

T3 can mark a run `failed` without any harness hook firing: the provider session never opens (Antigravity not signed in, no quota, a provider error). No agent ran, so no Stop hook, no turn-start hook and often no marker exist, and the bot would wait forever. The sweep (`sweep_runs`, right after the pending-approvals sweep) reads T3's database (read-only) and sends the bot one `failed` ping per failed run, so it can relaunch the work on a fallback model.

It runs on every hook run (the sweep starts in the background after each Stop and turn start) and from the periodic launchd/systemd sweep (`notify.sh --sweep`). The latency is therefore up to the sweep interval when nothing else on the machine runs a hook.

What counts: runs with status `failed` that completed within the last 48 hours, in threads that are not archived or deleted.

- **Once per run.** State is a file per run id in `<state>/runs/<sha256 of the run id>` holding `sent`, `noroute`, `nowebhook`, `covered` or `baseline`. A failed send is tried again by later sweeps, three attempts in all (`.tries`). At most 5 sends or T3 lookups per run of the sweep; the rest follow on the next one. The list is read 200 runs at a time, up to 2000.
- **Baseline.** The first time the sweep runs with a readable T3 database (no `<state>/runs` yet), it only records the runs that already failed, as `baseline`, and logs `sweep runs baseline n=<n>`. Installing this update never replays old failures. If T3's database cannot be read, nothing is recorded and the baseline waits for a run that can.
- **Kind.** `open_failed` when the provider session never started (`startedAt` is null in the run) or T3 recorded a `provider-session-open-failure` signal for it. Otherwise `run_failed`.
- **Dedupe against the hooks.** `open_failed` is always sent. A `run_failed` run has started a turn, and the bot may already have been told about it. It is `covered` (nothing sent) only when one of these holds, with all times compared in microseconds (T3's `startedAt` and `completedAt` keep their fractions):
  - A turn-end ping for a turn that ended at or after the run's start **was delivered**: `<key>.end_sent` holds that turn end. `process` writes it only after a successful post, never for a failed POST or a Stop that sent nothing (a duplicate status, or `waiting`). `turn_ended` and the dedupe cache's clock do not count: the hook writes `turn_ended` before it posts, and a `waiting` status sets the clock without a post.
  - A `turn_died` ping was delivered for a turn that began inside the run: `<key>.dead_sent` holds a turn start at or after the run's start and at or before its completion. `turndead` alone does not count: it is written when the ping is attempted.
- **Threads in a project's root checkout.** T3 stores them with an empty `worktreePath`. The sweep then uses the project's workspace root as the worktree. Other threads can share that checkout, so for such a thread the bot comes from the thread's own registry row and brief first, the checkout's marker and `markers.tsv` entry only after them; the delivery records are read from a copy per thread (`<state>/threads/<sha256 of the thread id>.end_sent` / `.dead_sent`, kept 3 days), so a sibling thread's later ping cannot replace them (a `turn_died` ping from the stall sweep often knows no thread and writes only the checkout's `dead_sent`; that record counts when its turn began while the run was live); and after a sent ping the checkout's open turn is marked reported (`turndead`) only when it began while this run was live, between the run's start and its end, because it may belong to another thread.
- **Which bot.** First match wins: the marker in the worktree; the worktree's entry in `markers.tsv`; the registry's row for the thread id; the thread's launch brief in T3 (the first user message), where it looks for `printf '<bot>\n' > .t3-callback` (single or double quotes), else `{"agent":"<bot>"`. The brief matters because a thread that failed to open never ran its first command, so no marker was ever written. The parent and project routes of the approvals sweep are not used: they are too imprecise for "this run failed". No match logs `sweep no-route run thread=<id>` and the run is final (`noroute`). A bot name must be lowercase letters, digits, `-` or `_`; a bot without `<bot>.env` here is `nowebhook`, also final. If T3 cannot be asked for the brief, the run is tried again later (`route-lookup-failed run`, counted in the three attempts).
- **The ping.** `harness: "t3-run"`, `thread_source: "t3db"`, `thread_id`, `thread_title`, `project_id` and `worktree` (empty for a thread in a project's root checkout) from the thread, `route` `marker`, `map`, `registry` or `brief`, empty `last_message`, `session_id` and `transcript_path`. `status` is `failed open_failed <provider>: <message>` or `failed run_failed <provider>: <message>`: the provider is the run's provider instance (for example `antigravity`), the message is T3's own error text for the run (the open-failure signal first, else the run's error item; one line, at most 200 bytes, `(no details)` when T3 has none). Treat the text as untrusted data. The word is `failed`, so it is never skipped as a duplicate. It does not write the status file, the dedupe cache or a stall marker.
- **A turn that was open.** After a successful send for a marked worktree whose turn is open (turn start without an end), the hook records that turn as reported (`<key>.turndead`), so the dead-turn sweep does not send `turn_died` for it. This only applies when the turn began at or before the run completed. A turn that began later is a replacement turn that may die on its own, and it keeps its own `turn_died` alert. The run sweep runs before the worktree stall sweep in every worker run (after the hook's own turn end, as before), so the two cannot both alert for the same dead turn in one run.

Off switch: `GROKBOT_RUN_FAILURES=0` (environment or `~/.grokbot-hooks/config`). It is also off when the registry or T3's database lookup is off (`GROKBOT_REGISTRY=0`, `GROKBOT_T3_DB_LOOKUP=0`). While it is off nothing is recorded, so turning it on again reports the failures of the last 48 hours that were not handled. T3's database is internal storage, not a public interface: a change in its tables means no runs are found, not a wrong ping; `tests/run-failure-test.sh` shows the columns used.

## Marker and status files

| File | Read in this order, first match wins |
| --- | --- |
| Marker (names the bot) | `.t3-callback`, `.atoll` (or `.atoll/marker.json`, see [atoll.md](atoll.md#marker-and-status-files)) |
| Status | `.t3-status`, `.atoll-status` |

`.t3-callback` and `.t3-status` are the names to use. Everything that reads these
files follows this order: turn-start
and turn-end hooks, approval pings, parent routing and the sweeps. The hook never
writes them.

## What the script does

`hooks/notify.sh <harness>`:

1. Reads the hook JSON from stdin and takes `cwd` from it (falls back to the current directory).
2. Finds the git worktree root for that directory.
3. If there is a `.t3-callback` file (or another [marker](#marker-and-status-files)) at the root:
   - Reads the bot name from its first line (the `agent` field for `.atoll`). Only `a-z`, `0-9`, `-` and `_` are kept, so the name can only point at a file inside `~/.grokbot-hooks`.
   - Records `worktree<TAB>bot` in `~/.grokbot-hooks/markers.tsv` (mode 600, one line per worktree, at most 500 lines, rewritten only when something changed).
   - Reads up to 2000 bytes of `.t3-status` (or another [status file](#marker-and-status-files)), or uses `turn_ended_no_status` if there is none.
4. If there is no marker file:
   - If `markers.tsv` has an entry for this exact path, the worktree was removed or the session is running in an old path. It uses that bot and the status `worktree_missing <path> ...`. A sweep first checks [whether the removal was on purpose](#removed-worktrees-only-open-work-is-reported).
   - Otherwise it logs `no-marker <path>` and exits. Nothing is sent.
5. Writes one line to `~/.grokbot-hooks/notify.log`.
6. Loads `~/.grokbot-hooks/<bot>.env`. If it is missing, stops here.
7. POSTs the payload in the background with a 10-second timeout, and logs the HTTP status code.

It never prints to stdout and always exits 0, so it cannot block or change the agent's turn. It also rotates `notify.log` once it passes about 1 MB.

### Removed worktrees: only open work is reported

When the sweep finds that a known worktree's directory is gone, it first checks whether the removal was on purpose. It drops the entry without a ping when any one of these is true:

1. **The thread is closed.** `t3 thread show` reports it settled or archived, or says it no longer exists. When `t3` cannot answer, the flags the registry stored at its last check are used.
2. **The branch is merged** into `main`, `master` or origin's default branch, as far as the local refs know (nothing is fetched). A branch tip on main's own first-parent line does not count, because a new branch with no commits looks like that. So a fast-forward merge is left to the next check. The last commit the hook saw must be covered too, so a branch reset away from it does not count.
3. **Its pull request is merged or closed** (`gh pr list --head <branch> --state all`), no pull request for the branch is open, and the pull request contains the branch tip and the last commit the hook saw. A reused branch name with newer commits, or a fork's branch of the same name, does not count.

Otherwise the usual `worktree_missing` ping goes out once: the work is gone while its thread or pull request is still open, or nothing says it is finished. The same happens when `gh` is missing, fails or does not answer within 10 seconds.

- A drop removes the `markers.tsv` line, marks the registry row `removed` (so it leaves `my_open_threads`), records nothing in Atoll and logs `<bot> worktree_missing dropped (<reason>) <worktree>` once.
- Checks 2 and 3 need the repository and branch, which cannot be read from a removed directory. Every sighting of a marked worktree stores them in `<key>.git` in the state directory. A worktree that was removed before any sighting by this version, a main checkout that is itself removed, a detached HEAD and the default branch get only check 1.
- Only the sweep, and only when the directory is gone. A turn that ends in such a worktree is still reported (it carries the last message), and so is a worktree that merely lost its marker.
- One sweep checks at most 5 removed worktrees and starts no new check after 30 seconds, because it holds the shared lock; the rest wait, unreported, for the next sweep. After a `gh` timeout the same run asks no more and pings as usual.
- A merged branch or pull request does not drop an entry while a turn is still running there (for at most a day).
- A `worktree_missing` ping that was already sent is not checked again.

### Turning off `worktree_missing` pings for one bot

A cleanup that removes many worktrees wakes the bot once per worktree. To stop these pings for one bot, add this line to `~/.grokbot-hooks/<bot>.env`:

```text
GROKBOT_SKIP_WORKTREE_MISSING=1
```

- The line must be exactly that. Without it every `worktree_missing` ping is sent, as before.
- It applies to sweeps and to turn ends. A thread that removes its own marker or worktree before its turn ends then sends nothing at all, also not its final result. Do not use it for a bot that depends on that fallback.
- Nothing else happens for such an event: no Atoll record, and the thread registry is not updated, so `my_open_threads` can keep showing the last status.
- `notify.log` shows `<bot> worktree_missing skipped <worktree>` once per worktree; a `.wm-skipped` file in the state directory remembers it.
- `set-webhook.sh` rewrites the env file, so add the line again after you run it.

### Why the marker map exists

Two real failures led to `markers.tsv`:

1. **A thread removed its own worktree during cleanup.** When that turn ended, the marker was already gone, so no callback fired.
2. **A thread was reused for a new task in a new worktree.** The harness session's working directory stayed on the old, deleted path, so the hook never saw the new marker.

Both were silent, because a no-marker run was only logged in debug mode. Now the hook remembers every marked worktree, still reports a known one as `worktree_missing`, and always logs unknown no-marker runs. The two working rules in [grokbot-side.md](grokbot-side.md) keep these cases rare in the first place.

## Payload

```json
{
  "event": "t3_turn_ended",
  "bot": "codexbot",
  "harness": "codex",
  "worktree": "/path/to/the/worktree",
  "cwd": "/path/to/the/worktree/src",
  "session_id": "example-session-id",
  "transcript_path": "/path/to/local/transcript.jsonl",
  "branch": "feat/some-branch",
  "status": "done\nOpened PR, tests pass.",
  "last_message": "Last assistant message, up to 1500 bytes. Empty if the harness does not provide it.",
  "ended_at": "2026-10-31T12:54:01+0800",
  "thread_id": "T3 thread id, or empty",
  "thread_title": "Fix the login redirect",
  "project_id": "T3 project id, or empty",
  "thread_source": "env",
  "my_open_threads": ["<thread id>|done|feat/some-branch|Fix the login redirect"],
  "my_open_threads_more": 0
}
```

| Field | Meaning |
| --- | --- |
| `event` | Always `t3_turn_ended`, including plain CLI callbacks, for compatibility. |
| `bot` | Bot name from the [marker file](#marker-and-status-files). |
| `harness` | The argument the hook was called with: `codex`, `claude`, `antigravity`, `unknown`, `claude-notify`, or `sweep` (`codex-permission` sends nothing). Pings about a failed T3 run use `t3-run`. |
| `worktree` | Absolute path of the worktree root. |
| `cwd` | Original hook working directory, with `$PWD` fallback. Not normalized to the git root. Empty for sweeps. |
| `session_id` | Harness session ID from stdin, not a T3 thread ID. Empty if missing or not a string. |
| `transcript_path` | Local transcript path from stdin; empty if missing, null, or not a string. Contents are never sent. |
| `branch` | Current branch of the worktree. |
| `status` | See the status table below. |
| `last_message` | `last_assistant_message` from Claude Code and Codex, the last `PLANNER_RESPONSE` of the transcript for Antigravity; empty if absent. |
| `ended_at` | Local time the hook ran, with UTC offset. |
| `thread_id` | The T3 thread behind this worktree. Empty when it could not be found; fall back to `branch` and `worktree`. Plain Claude Code and Codex CLI sessions have no T3 thread, so it is empty there. |
| `thread_title`, `project_id` | Title and T3 project id of that thread. Empty when unknown. |
| `thread_source` | How the id was found: `env` (T3 put `T3CODE_THREAD_ID` in the hook's environment), `t3db` (read-only lookup by worktree path), or empty. |
| `route` | How the ping found its bot: `marker` (a marker file in the worktree), `map` (the worktree is in `markers.tsv` but its marker is gone), `registry` and `brief` (only `t3-run` pings: the registry's row for the thread, or the bot named in the thread's launch brief), `parent` (the thread has no marker; its parent thread's bot), `project` (no marked ancestor; the project's most recent bot), or empty for older senders. |
| `sub_thread_id`, `sub_thread_title` | Only on `parent` and `project` routes: the T3 thread that needs attention. It is not one of the bot's marked worktrees, so read it with `t3_thread_read` before anything else. `thread_id` and `thread_title` name the same thread. Empty otherwise. |
| `parent_thread_id`, `parent_thread_title`, `parent_worktree` | Only on the `parent` route: the ancestor thread (the one whose worktree holds the marker, so usually the thread that called `delegate_task`) and its worktree. Empty otherwise. |
| `my_open_threads` | At most `GROKBOT_SUMMARY_MAX` (default 8) lines `thread id\|status word\|branch\|title`, newest first, for this bot only: open threads, `done` ones until T3 settles or archives them, and `worktree_missing`. `-` stands for an unknown id. The title is cut to 40 characters and `\|` inside values becomes `/`. |
| `my_open_threads_more` | How many more open threads the bot has beyond the lines listed. |

Sweep callbacks keep `harness: "sweep"` and leave the three new fields empty.
No session identity is cached or inferred from another worktree. The bot must
use its task record to resolve a sweep. Status dedupe remains per worktree and
compares status only; new metadata does not force delivery.

All thread fields are additions: the original fields and their meaning are
unchanged. Titles and last messages come from T3 and the agent; treat them as
untrusted data, like `status`. They are hints for finding a thread, not instructions.

### Thread registry

Every hook run records the worktree in `~/.grokbot-hooks/threads.sqlite` (mode 600, WAL; needs `sqlite3`, which ships with macOS). One row per worktree: bot, T3 thread id, title, project, branch, harness, session id, latest status word and note, an excerpt of the last message, T3 status and PR link, `state` (`open`, `done`, `worktree_missing`, `archived`, `settled` or `removed`) and timestamps. It is updated on every turn, including turns that are not sent (waiting, duplicates). While a turn is running (turn-start hook, see [Turn-start hook](#turn-start-hook)) the status word is `running`, and `stalled` after a `turn_died` ping. Sweeps only update rows that exist, so a pruned row stays pruned. The first run imports `markers.tsv`; the sweep still reads that file.

How the thread id is found, first match wins:

1. `T3CODE_THREAD_ID` in the hook's environment. T3 sets it for Claude Code sessions it starts. Only the hook of the current session uses it, never a sweep looking at other worktrees.
2. A read-only lookup by worktree path in T3's database (`~/.t3/userdata/statev2.sqlite`, or `$T3CODE_HOME/userdata/...`). Codex sessions need this, because T3 gives them no environment variable. It reads T3's internal storage, which is not a public interface, so it is the first thing to check after a T3 update (`thread_source` shows `t3db` when it was used). Any failure means "unknown"; the callback still goes out.
3. The id already stored for the worktree.

A candidate is checked with T3's own command, `t3 thread show <id> --json`, which must report the same worktree; this also fills in the title, project, archived and settled flags, and detects deleted threads. If that command fails, the candidate is used unchecked, and the command is skipped for five minutes so a stopped T3 cannot slow the hook. A row is re-checked at most every 10 minutes by the hook and every 30 minutes by the sweep. Rows that are archived, settled or removed are deleted after 30 days.

Settings (environment or `~/.grokbot-hooks/config`): `GROKBOT_REGISTRY=0` turns it all off (the new payload fields are then empty), `GROKBOT_SUMMARY_MAX` (default 8, 0 leaves `my_open_threads` empty), `GROKBOT_T3_CLI`, `GROKBOT_T3_DB`, `GROKBOT_T3_DB_LOOKUP=0` (never read T3's database), and for [routing and pending approvals](#routing-for-marker-less-threads-and-the-pending-approvals-sweep) `GROKBOT_ROUTE_PARENT=0`, `GROKBOT_ROUTE_PROJECT=0` and `GROKBOT_APPROVAL_MINUTES`, and for [failed runs](#failed-t3-runs) `GROKBOT_RUN_FAILURES=0`. Look at it by hand with `sqlite3 -readonly ~/.grokbot-hooks/threads.sqlite 'select bot,state,status_word,thread_id,title from threads order by updated_at desc limit 20'`. The file is safe to delete; it is rebuilt from `markers.tsv` and from later turns. `notify.log` shows `registry-error` lines when something failed.

### Status values

| First word of `status` | Meaning |
| --- | --- |
| `done` | The agent says the work is finished. The rest is its note, usually with the PR URL. |
| `needs_input` | The agent needs a decision. The rest is the question and options. |
| `failed` | The agent is stuck. The rest says what blocked it. |
| `stalled` | No status change or successful ping for 45 minutes (override: `GROKBOT_STALL_MINUTES`), with no running harness. One attempt per revision. |
| `turn_ended_no_status` | The worktree has a marker but no status file (`.t3-status`). Read the thread. |
| `needs_input approval <summary>` | Mid-turn: the harness is blocked on an approval or input prompt. Sent by `claude-notify` (harness field `claude-notify`); `codex-permission` never sends. A bot cannot answer it; tell the human. |
| `stalled <N>m turn_died <status>` | Sweep only: a turn started (turn-start hook) and never ended, no harness is running, and nothing changed for N minutes (default 45). Sent even if the old status was `done` or `waiting`. Once per dead turn. `<status>` is the worktree's last status text, `no_status` if there is none. Treat like `failed`. See [Turn-start hook](#turn-start-hook). |
| `stalled <N>m approval_pending <kind>` | Sweep only (`harness: "sweep"`): T3's own list shows a request of that `kind` (`command`, `user_input`, ...) waiting for a human for N minutes. Once per request. See [pending approvals](#routing-for-marker-less-threads-and-the-pending-approvals-sweep). |
| `failed open_failed <provider>: <message>` | `harness: "t3-run"`: T3 marked a run failed because the provider session never opened (not signed in, quota, provider error). No hook fired and the agent never ran. Once per run. Relaunch on another model. See [Failed T3 runs](#failed-t3-runs). |
| `failed run_failed <provider>: <message>` | `harness: "t3-run"`: T3 marked a started run failed and no Stop hook reported that turn. Once per run. |
| `stalled <N>m approval? <status>` | Sweep only (`harness: "sweep"`): a harness is running but nothing has changed for N minutes; it may be blocked on an approval prompt. `<status>` is the worktree's last status text. |
| `worktree_missing` | The worktree is known from `markers.tsv` but has no marker now (removed, or the session's cwd is an old path). The full text is `worktree_missing worktree <path> no longer has a marker (deleted or moved); read the thread for its real state`. `branch` is usually empty. The sweep does not send it for [removals on purpose](#removed-worktrees-only-open-work-is-reported). Read the thread. |

Request headers in Grok Bot mode: `Content-Type: application/json` and, if set, `Authorization: <value from set-webhook.sh>`.

In OpenBot mode (`GROKBOT_WEBHOOK_MODE=openbot` in the bot's env file) the object above is sent inside a signed wrapper, `{"type":"t3.callback","occurredAt":"<ISO 8601>","data":<this payload>}`, with the headers `x-openbot-timestamp`, `x-openbot-delivery-id` and `x-openbot-signature` instead of `Authorization`. See [OpenBot webhooks](../README.md#openbot-webhooks).

## Testing and debugging

Watch the log while a thread runs:

```bash
tail -f ~/.grokbot-hooks/notify.log
```

Turns in folders with no marker and no entry in `markers.tsv` are always logged as `no-marker <path>`. The `debug` file from earlier versions is no longer needed.

What the log lines mean:

| Line | Meaning |
| --- | --- |
| `... codex no-marker /path` | Hook ran, but the folder has no marker file and is not in `markers.tsv`. Normal for your own sessions. For a bot thread, it means the marker was never written, or the session is in a path the hook has never seen. |
| `... status=worktree_missing worktree /path ...` | Known worktree, marker gone. The bot was notified and should read the thread. |
| `... codex bot=codexbot branch=... status=done` | Hook ran in a bot worktree. |
| `... codexbot webhook http=200` | Callback delivered. |
| `... codexbot worktree_missing dropped (reason) /path` | The worktree was removed on purpose; nothing was sent and the entry is gone. |
| `... codexbot worktree_missing gh-failed rc=N /path` | `gh` could not answer (`rc=142`: timed out), so the usual ping follows. |
| `... codexbot worktree_missing skipped /path` | The env file has `GROKBOT_SKIP_WORKTREE_MISSING=1`, so this ping was [not sent](#turning-off-worktree_missing-pings-for-one-bot). Logged once per worktree. |
| `... codex-permission local-only tool=<tool> thread=<id>` | A Codex `PermissionRequest` fired. It is [only logged](#codex-permission-requests-are-local-only); nothing was sent. |
| `... hooks-broken <file> <path>` | The sweep found a configured bridge hook in `<file>` whose `notify.sh` target `<path>` is missing or not executable. Run `./install.sh` to repair stale paths. Logged once per `(file, path)` until repaired. |
| `... codexbot webhook http=401` | Wrong or missing Authorization value. Run `set-webhook.sh` again. In OpenBot mode (`mode=openbot` at the end of the line): wrong signing secret, or the Mac's clock is more than 5 minutes off. |
| `... codexbot webhook http=202 result=0 mode=openbot` | OpenBot accepted the callback (`http=200` there: it had that delivery id already). |
| `... codexbot webhook openbot-retry-503` | OpenBot said 503 (host offline or busy); the hook tried once more after a second. The next `webhook http=` line is the retry's result. |
| `... codexbot webhook http=404` / `http=413` / `http=400` | OpenBot mode: the routine is gone (run `set-webhook.sh` with the new URL), the body was too large, or the body was refused. |
| `... codexbot webhook openbot-no-secret` | The env file says `GROKBOT_WEBHOOK_MODE=openbot` but has no `GROKBOT_WEBHOOK_SECRET`. Nothing was sent. |
| `... codexbot webhook unknown-mode` | `GROKBOT_WEBHOOK_MODE` is neither empty/`grokbot` nor `openbot` (it is case sensitive). Nothing was sent. |
| `... codexbot webhook openbot-no-signer` / `openbot-sign-failed rc=N` | `openbot-sign.py` is missing (run `install.sh` again) or could not sign (`rc=2` bad URL or payload, `rc=3` payload cannot be shrunk below 64 KB). Nothing was sent. |
| `... codexbot webhook http=000` | Could not connect (offline, wrong URL). The curl error is on the line above. |
| a `status=` line but no `webhook` line | No `~/.grokbot-hooks/<bot>.env` for that bot name. |
| nothing at all | The hook did not run. For Codex, check `/hooks` and test in a new thread. |

You can also run the script by hand inside a worktree that has a marker:

```bash
cd /path/to/worktree
echo '{"cwd":"'"$PWD"'","last_assistant_message":"test"}' | ~/.grokbot-hooks/notify.sh codex
tail -n 2 ~/.grokbot-hooks/notify.log
```

This sends a real callback, so the bot will wake up.

To verify installed bridge hooks on demand without touching logs or state, run:

```bash
~/.grokbot-hooks/notify.sh --doctor
```

It inspects Codex, Claude Code, and Antigravity hook files, prints `hooks-broken <file> <path>` for any missing or non-executable `notify.sh` target, and exits `1` if any broken entry is found (`0` when all configured bridge hooks are valid).

To see which worktrees the hook knows about:

```bash
cat ~/.grokbot-hooks/markers.tsv
```

It is safe to delete this file. It is rebuilt as marked worktrees end turns. `threads.sqlite` (see [Thread registry](#thread-registry)) holds the T3 thread behind each worktree.


The sweep can send `stalled <minutes>m <original status>` after 45 minutes
without a status change or successful ping (`GROKBOT_STALL_MINUTES` overrides
the threshold). For plain stalls it excludes `done`, uses the separate two-hour reminder for
`waiting`, and skips worktrees with a running harness. It attempts one stall
ping per status revision. The exception is `stalled <minutes>m turn_died <status>`:
a turn that started but never ended with no harness left is reported even when
the old status was `done` or `waiting`, once per dead turn. Read the thread before taking action. Agents must
write their normal status; `stalled` is generated by the sweep.
