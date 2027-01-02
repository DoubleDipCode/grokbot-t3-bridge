# grokbot-t3-bridge

Connect Grok Bot agents to plain Claude Code, plain Codex CLI, or [T3 Code](https://t3.codes) ([source](https://github.com/pingdotgg/t3code)) and get woken up when a coding thread finishes, instead of polling it.

T3 Code is a desktop app that runs coding agents such as Codex and Claude Code in threads, each in its own git worktree. Grok Bot can drive it through T3's remote MCP connector: list projects, launch a thread with a brief, read it, reply to it. This repo covers that setup, plus a small hook that tells the right bot when a coding turn ends.

## Choose your harness

Which harness do you use? Follow one path:

- **[T3 Code](docs/t3.md):** start, track, read, and nudge threads through T3 MCP.
- **[Plain Claude Code](docs/claude-code.md):** start with `claude` or `claude -p`;
  track the session ID and transcript path; continue with `claude -p --resume`.
- **[Plain Codex CLI](docs/codex-cli.md):** start with `codex` or `codex exec`;
  track the session ID; continue with `codex exec resume`.
- **Google Antigravity CLI (`agy`)**, plain or run by T3 Code: `Stop` and
  `PreInvocation` hooks, installed by `install.sh`. See [docs/hooks.md](docs/hooks.md#antigravity).

All paths use the same `notify.sh`, marker, status words, and webhook setup.
For plain CLI use, the bot needs shell access to the agent machine to read local
history or resume a stopped session. Without it, the bot can only notify you.
This bridge cannot steer a live interactive CLI or approve tools. Read each
file before installation. The one-shot prompt asks which path to build and
requires your approval of the files before it installs them.

The quickstart and T3 workflow below are for **T3 Code**. Plain CLI users should
follow their linked guide and [shared CLI setup](docs/cli-setup.md).

## Don't want to run our scripts? Have your bot build it

You don't have to trust the code in this repo. [ONE-SHOT-PROMPT.md](ONE-SHOT-PROMPT.md) is a single prompt you can paste into your own Grok Bot, or any agent with shell access to your agent machine. It describes the whole setup as a spec, so your agent writes its own version, shows you every file before installing, and leaves the secrets for you to enter yourself.

## Optional: send events through Atoll

With [Atoll](docs/atoll.md) the hook reports each ping there first and keeps the
direct post as the fallback. The marker can then be `.atoll` with the issue the
thread works on, and the status file `.atoll-status`.

## Optional: report each turn's tool and model to Atoll

A separate small service (Linux, T3 Code) tells Atoll which tool and model ran each turn that has a run
there, without titles, messages or paths, without waking a bot and without changing or creating runs. It is
not part of `install.sh` and starts in dry-run. See
[docs/turn-runtime.md](docs/turn-runtime.md); `turn-runtime.sh off` stops it.

## Marker and status files

A bot marks a worktree with `.t3-callback` (one line: the bot name) and the agent
writes its status to `.t3-status`. The `.atoll` forms above work too. First match
wins:

| File | Order |
| --- | --- |
| Marker | `.t3-callback`, `.atoll` |
| Status | `.t3-status`, `.atoll-status` |

## The problem

Without a callback, a bot that launches a T3 thread has no way to know when the work is done. In practice ours ended up waiting on threads in 10-minute stretches and re-reading the thread activity each time. That burned tokens on reading the same messages over and over, and it still missed stalls: a thread that stopped to ask a question could sit for a long time before anyone noticed.

## The solution

Coding harnesses have a `Stop` hook that runs every time the agent ends a turn. We point it at one script, `notify.sh`. If the worktree was launched by a bot, the script POSTs a short JSON payload to that bot's Grok Bot webhook routine. The bot wakes up, reads only the latest messages, and acts: sends the PR link, answers a question, or escalates to you.

```mermaid
flowchart TD
    A[Grok Bot] -->|t3_thread_launch: brief, worktree| B[T3 Code via remote MCP]
    B --> C[Codex / Claude Code works in the worktree]
    C -->|writes .t3-status before ending the turn| C
    C -->|turn ends| D[Stop hook runs notify.sh]
    D --> E{.t3-callback marker in worktree?}
    E -->|no| F[Do nothing]
    E -->|yes| G[Read bot name from .t3-callback and status from .t3-status]
    G -->|Actionable or stale status: POST JSON| H[That bot's Grok Bot webhook routine]
    H --> I[Bot wakes, reads only the latest messages]
    I --> J[Reports the PR, answers the question, or escalates to you]
```

## T3 Code quickstart

You need macOS or Linux with `bash`, `jq`, `git`, `perl`, `shasum` and `curl` on the machine where T3 Code runs.

1. **Connect T3 Code to Grok Bot.** Turn on T3 Connect remote access in T3 Code, then add T3's remote MCP as a connector in Grok Bot and authorize it with OAuth. Details: [docs/t3-mcp-setup.md](docs/t3-mcp-setup.md).

2. **Install the hook** on the machine that runs T3 Code:

   ```bash
   git clone https://github.com/DoubleDipCode/grokbot-t3-bridge.git
   cd grokbot-t3-bridge
   ./install.sh
   ```

   This copies the scripts to `~/.grokbot-hooks`, then adds `Stop` and `PermissionRequest` entries to `~/.codex/hooks.json` and `Stop` and `Notification` entries to every Claude config dir it finds: `~/.claude`, `$CLAUDE_CONFIG_DIR`, and every other `~/.claude-*` directory that contains a `settings.json` (for example one per provider, set with `CLAUDE_CONFIG_DIR`). See [Configuration](#configuration) to add or replace dirs. It also adds a `grokbot-t3-bridge` entry (`PreInvocation` and `Stop`) to `config/hooks.json` in `~/.gemini` and in every T3 Code Antigravity profile (`~/.t3/userdata/providers/antigravity/*/`); run `./install.sh` again after you add a new Antigravity provider in T3, because each profile has its own hooks file ([Antigravity](docs/hooks.md#antigravity)). It merges into existing JSON without dropping other keys and prints none of their contents. Running it again changes nothing.

3. **Trust the hook in Codex.** Run `codex`, type `/hooks`, and trust the "Notifying Grok Bot" hook. Trust the `PermissionRequest` one as well (it only writes a local log line). Claude Code has no trust step. See [docs/hooks.md](docs/hooks.md).

4. **Create a webhook routine per bot**, named "T3 callback", using [templates/routine-prompt.md](templates/routine-prompt.md) as its prompt. In Grok Bot, copy its URL and Authorization header from the routine panel. In OpenBot, create a webhook routine and copy its URL and signing secret; see [templates/openbot-routine-prompt.md](templates/openbot-routine-prompt.md). See [docs/grokbot-side.md](docs/grokbot-side.md).

5. **Store each bot's webhook** on the Mac (or Linux machine):

   ```bash
   ~/.grokbot-hooks/set-webhook.sh codexbot
   ```

   It asks whether the webhook is `grokbot` or `openbot` (or pass it: `set-webhook.sh codexbot openbot`). For `grokbot` it asks for the URL and then the Authorization header value; for `openbot` it asks for the URL and then the signing secret. The Authorization value, the OpenBot URL and the OpenBot signing secret are entered with hidden input. It writes `~/.grokbot-hooks/codexbot.env` with mode 600. Bot names are lowercase letters, digits, `-` and `_`.

   Each bot has its own env file, so bots can be moved from Grok Bot to OpenBot one at a time: run `set-webhook.sh <bot> openbot` for the bots that moved, and leave the rest as they are. See [OpenBot webhooks](#openbot-webhooks).

6. **Add the brief footer** from [templates/brief-footer.md](templates/brief-footer.md) to every brief the bot sends to T3. It tells the coding agent to write a marker and a status file. The footer uses the Atoll form (`.atoll`, `.atoll-status`); `.t3-callback` and `.t3-status` work the same way (see [Marker and status files](#marker-and-status-files)).

7. **Test it.** Have the bot launch a small thread, then watch `~/.grokbot-hooks/notify.log`. You should see a `status=` line followed by `webhook http=200`.

To remove the hook entries later, run `./uninstall.sh`.

## OpenBot webhooks

A bot's webhook is either a Grok Bot webhook (the default) or an OpenBot webhook. OpenBot webhook routines only accept signed requests, so `notify.sh` has a second mode. The mode is set per bot, in its env file, and is never guessed:

| `~/.grokbot-hooks/<bot>.env` | Request |
| --- | --- |
| `GROKBOT_WEBHOOK_URL`, `GROKBOT_WEBHOOK_AUTH` (no mode line) | Grok Bot mode, unchanged: the payload as the body, an `Authorization` header. |
| `GROKBOT_WEBHOOK_MODE=openbot`, `GROKBOT_WEBHOOK_URL`, `GROKBOT_WEBHOOK_SECRET` | OpenBot mode: signed, payload wrapped. Any other mode value sends nothing and logs `unknown-mode`. |

Set it up:

1. In OpenBot, create a webhook routine for the bot ("T3 callback") with the prompt from [templates/openbot-routine-prompt.md](templates/openbot-routine-prompt.md). Copy its URL and signing secret.
2. Run `~/.grokbot-hooks/set-webhook.sh <bot> openbot` and paste both when asked (the secret prompt is hidden). Run `./install.sh` again first if you installed an older version: it adds `openbot-sign.py`. OpenBot mode needs `python3` (macOS has it).
3. Test with a small thread and watch `notify.log`: `webhook http=202 result=0 mode=openbot`.

What OpenBot gets: `POST` with `Content-Type: application/json` and the body `{"type":"t3.callback","occurredAt":"<ISO 8601>","data":{...}}`. **The payload fields described under [Payload](docs/hooks.md#payload) are all inside `data`.** The headers are `x-openbot-timestamp` (Unix seconds), `x-openbot-delivery-id` (unique per event) and `x-openbot-signature: sha256=<hex HMAC-SHA256 of "<timestamp>.<delivery id>.<exact body bytes>" keyed with the signing secret>`.

Details that matter:

- **Every ping type uses it:** turn ends, approval prompts, the launchd sweep, stall and `turn_died` pings, and pings for routed sub-threads.
- **Success is 200 or 202.** 200 means OpenBot had this delivery id already. After a failure the status is not recorded as sent, so a later turn or sweep tries again, as in Grok Bot mode. A 503 (host offline or busy) is retried once after one second, with the same delivery id and body; the hook never waits longer. 401, 404, 413 and 400 are logged as `http=<code>` and are not retried at once.
- **Size:** the body stays under 64 KB (64,000 bytes). If it would not, `last_message` is shortened (`[truncated]`), then `my_open_threads` is dropped.
- **The secret stays off the command line.** `hooks/openbot-sign.py` reads the secret, URL and payload from stdin and prints a curl config that curl also reads from stdin. The secret, the URL and the signature are never in a process argument (so not in `ps`), never in `notify.log` and never in the environment of the child processes. `notify.log` shows only the HTTP status. The secret lives only in the mode-600 env file.
- **Clock:** OpenBot rejects a timestamp more than 300 seconds off its own clock (401). Keep the Mac's time synced.

## What's in here

```
README.md                 this file
ONE-SHOT-PROMPT.md        paste-in prompt for building your own version from scratch
install.sh                installs the hooks for Codex and every Claude config dir (idempotent)
uninstall.sh              removes the hook entries again
scripts/sync-global-rules.sh      builds ~/.codex/AGENTS.md from the shared rules file (see Global agent rules)
scripts/install-global-rules.sh   backs up, installs the sync script and its launchd agent
scripts/uninstall-global-rules.sh removes the launchd agent again
hooks/config-lib.sh       shared parser for the optional config file and Claude dir detection
hooks/notify.sh           Stop hook, turn-start hook, approval-prompt pings and sweeps (stalls, pending approvals, failed T3 runs): reads marker + status, POSTs to the bot
hooks/registry-lib.sh     thread registry (threads.sqlite): finds the T3 thread for each worktree, builds my_open_threads,
                          routes marker-less sub-threads to their parent's bot, lists T3's pending approvals
hooks/set-webhook.sh      stores one bot's webhook (Grok Bot URL + auth, or OpenBot URL + signing secret) in a chmod 600 file
hooks/openbot-sign.py     signs an OpenBot webhook request for notify.sh (secret via stdin, never argv)
turn-runtime/             optional service: tool and model of each T3 turn to Atoll (docs/turn-runtime.md)
examples/config.example   optional local config (copy to ~/.grokbot-hooks/config)
docs/t3-mcp-setup.md      connecting T3 Code's MCP to Grok Bot, and the tools bots use
docs/hooks.md             hook config per harness, payload schema, debugging
docs/approval-prompts.md  why Claude Code asks for approval on harmless commands, and the options for fewer prompts
docs/t3.md                T3 path and existing workflow links
docs/claude-code.md       plain Claude Code setup and resume
docs/codex-cli.md         plain Codex CLI setup and resume
docs/cli-setup.md         shared setup and limits for plain CLI sessions
templates/cli-*.md        plain CLI task footer and callback routine
docs/grokbot-side.md      webhook routine, brief additions, backup check, cleanup
templates/routine-prompt.md   prompt for the "T3 callback" routine
templates/openbot-routine-prompt.md   OpenBot webhook routine: setup and the wrapper line for the prompt
templates/brief-footer.md     text to append to every brief sent to T3
```

## Global agent rules: one file for Claude Code and Codex

Rules that every agent session on this Mac should follow live in **one file: `~/.agents/global-rules.md`**. Edit that file and nothing else.

- **Claude Code** loads it: `~/.claude/CLAUDE.md` is just the line `@~/.agents/global-rules.md` (plus any Claude-only lines you write below it). The other Claude config dirs (`~/.claude-personal`, `~/.claude-vmg`) symlink to that file.
- **Codex** cannot import files, so `~/.codex/AGENTS.md` is **generated**: a header, then the shared file, then `~/.agents/codex-only.md` if that exists. The Codex homes `~/.codex-api` and `~/.codex-t3/proxy` symlink to it. Do not edit it; a hand edit is replaced (a copy is kept in `~/.agents/.global-rules-sync/unsynced/`).
- A launchd agent (`com.grokbot.sync-global-rules`) runs `~/.grokbot-hooks/sync-global-rules.sh` whenever the shared file, `codex-only.md`, `AGENTS.md` or `CLAUDE.md` changes, at login and every 30 minutes. It writes nothing when nothing changed. Log: `~/.agents/.global-rules-sync/sync.log`. To run it by hand, run that script.

**Add a rule:** append a section to `~/.agents/global-rules.md`, for example `## Rule name (added YYYY-MM-DD, why)` and the text. Within seconds `AGENTS.md` is rebuilt; new Claude Code and Codex sessions pick it up (sessions already running keep what they loaded). Claude-only rule: put it in `~/.claude/CLAUDE.md` below the import line. Codex-only rule: put it in `~/.agents/codex-only.md`.

**Installers that edit these files.** The Atoll skill installer and the CI run notifier rewrite their block between `<!-- ATOLL:GLOBAL-INSTRUCTIONS:START/END -->` and `<!-- CI-RUN-NOTIFICATIONS:START/END -->` markers in `AGENTS.md`, and the notifier also appends its block to `CLAUDE.md`. Before it rebuilds, the sync copies those two blocks back into the shared file and removes the copy from `CLAUDE.md`, so a re-run of either installer is kept, not overwritten, and nothing is duplicated. Both installers refuse a symlink target, which is why `~/.codex/AGENTS.md` and `~/.claude/CLAUDE.md` stay regular files. A new marker name needs adding to `MARKERS` in the script.

**On the devbox (Linux)** the same files and script are used, and a systemd user timer (`grokbot-sync-global-rules.timer`, every 30 minutes and 2 minutes after boot) runs `~/.grokbot-hooks/sync-global-rules.sh` in place of the launchd agent. The devbox has its own copy of `~/.agents/global-rules.md`: a rule that both machines need goes into both copies. Check it with `systemctl --user list-timers grokbot-sync-global-rules.timer`.

**Devbox rule: Docker needs a CI host lease** (added 2026-12-08, BOA-7752, runner-fleet PR #10). The devbox copy has this section after "No Docker on this MacBook":

```markdown
## Docker on the devbox needs a CI host lease (added 2026-12-08, Anton's rule)
- On the devbox, before starting Docker, Supabase or any local E2E stack, run it under a CI host lease: `ci-lease run --heavy --label <thread or worktree> -- <command>` for a command that ends, or `ci-lease hold --heavy --label <label> --compose-project <project>` for a stack left running, then `ci-lease release --label <label>` when done.
- Stop your stacks when finished. Stacks without a lease that are older than 2 hours are stopped automatically.
- Never start containers on the Macs.
```

**Safety.** The sync refuses to run (exit 3, prints no match) if the shared or Codex-only file contains secret-like text, so keep secrets out of these files.

**Set up or repair:** `bash scripts/install-global-rules.sh` (idempotent; first run keeps `CLAUDE.md.bak-pre-sync` and `AGENTS.md.bak-pre-sync`; `--seed` starts a missing shared file from AGENTS.md). Remove with `bash scripts/uninstall-global-rules.sh`; to go back to hand-kept files copy the two `.bak-pre-sync` files over the live ones. Test: `bash tests/sync-global-rules-test.sh`.

## Thread registry: bots never list threads

Each callback names the T3 thread it belongs to. The hook finds it from the `T3CODE_THREAD_ID` environment variable that T3 sets for Claude Code sessions, or for Codex from a read-only lookup of the worktree path in T3's database, and checks it with `t3 thread show`. It keeps one row per worktree in `~/.grokbot-hooks/threads.sqlite` and adds these fields to the payload:

- `thread_id`, `thread_title`, `project_id`, `thread_source`
- `route`, `sub_thread_id`, `sub_thread_title`, `parent_thread_id`, `parent_thread_title`, `parent_worktree`: how the ping found its bot (`marker`, `map`, `parent`, `project`) and, for a routed sub-thread, which thread needs attention and which parent it belongs to (see [below](#delegated-sub-threads-and-t3s-own-list-of-pending-approvals))
- `my_open_threads`: up to 8 short lines `id|status|branch|title` for that bot's open threads (`done` ones until T3 settles or archives them, and `worktree_missing`), plus `my_open_threads_more`

So the routine can go straight to `t3_thread_read` with `thread_id` and answer "which of my threads are open" from the payload, with no `t3_thread_list` or `t3_thread_search`. Nobody writes registry entries by hand. Old payload fields are unchanged. Details, fallbacks and risks (the Codex lookup reads T3's internal storage): [docs/hooks.md](docs/hooks.md#thread-registry).

## Per-bot options

An optional line in `~/.grokbot-hooks/<bot>.env` stops pings that only add noise. It is off by default. The line must be exactly as shown (no `export`, quotes, spaces or trailing comment). `set-webhook.sh` rewrites the file, so add the line again after you run it. The old `GROKBOT_INSTANT_APPROVAL=0` line is ignored. `codex-permission` only logs locally ([Codex permission requests](docs/hooks.md#codex-permission-requests-are-local-only)).

| Line | What it stops | What still arrives | Use it when |
| --- | --- | --- | --- |
| `GROKBOT_SKIP_WORKTREE_MISSING=1` | Every [`worktree_missing`](#actionable-status-and-stall-checks) ping, from sweeps and from turn ends. Without it, the sweep already stays quiet for [removals on purpose](docs/hooks.md#removed-worktrees-only-open-work-is-reported). | Pings for worktrees that still have their marker. [Limits](docs/hooks.md#turning-off-worktree_missing-pings-for-one-bot). | A cleanup removes many worktrees, and each one would wake the bot. |

## Approval-prompt pings

A thread that waits for permission has not ended its turn, so the Stop hook has not run.

- **Claude Code** sends `needs_input approval <summary>` through the `Notification` hook (`notify.sh claude-notify`) for permission and input prompts. It ignores other notification types.
- **Codex** can fire `PermissionRequest` before it automatically approves a tool call. The hook (`notify.sh codex-permission`) logs only the tool name and T3 thread ID in `notify.log`. The [pending-approvals sweep](#delegated-sub-threads-and-t3s-own-list-of-pending-approvals) reports requests that T3 still lists as pending for at least 3 minutes by default. Codex outside T3 gets no approval alert.

`install.sh` registers `Notification` in each Claude config directory and `PermissionRequest` in `~/.codex/hooks.json`. It also registers `UserPromptSubmit` for [dead turns](#dead-turns). Trust each Codex hook in `/hooks`.

The sweep runs after Stop events and when a scheduler runs `notify.sh --sweep`. The threshold determines eligibility. Delivery depends on the next sweep.

As a fallback, the sweep sends `stalled <N>m approval? <status>` when a harness is running in a marked worktree but nothing has changed for `GROKBOT_STALL_MINUTES` (default 45). Details: [docs/hooks.md](docs/hooks.md#approval-prompt-pings).

### Delegated sub-threads and T3's own list of pending approvals

A builder that a bot's thread starts with `delegate_task` (or any thread a bot launches without writing `.t3-callback`) has no marker, so the hooks above used to log `no-marker` and stay silent. Two things close that gap:

- **Routing.** An approval ping from a worktree with no marker asks T3 who the thread's parent is (`lineage.parentThreadId`, the same value `t3 thread show --json` calls `parentThreadId`) and walks up to the first ancestor whose worktree has a marker (or whose thread id the registry already knows). That ancestor's bot gets the ping, with `route: "parent"`, `sub_thread_id`, `sub_thread_title` and `parent_thread_id`. A thread that an agent launched over MCP and that has no bot-owned ancestor goes to the bot that last worked in the same T3 project (`route: "project"`). Threads you start yourself in the T3 window never take that fallback. Turn off with `GROKBOT_ROUTE_PARENT=0` / `GROKBOT_ROUTE_PROJECT=0`.
- **Pending approvals sweep.** T3 itself keeps every approval prompt and question that is still waiting for a human. The sweep reads that list (read-only) and pings once per request for requests pending for at least `GROKBOT_APPROVAL_MINUTES` minutes (default 3), as `stalled <N>m approval_pending <kind>`, for marked threads and routed sub-threads alike. This also catches a prompt that no hook reported. It sends at most 5 pings per run and retries a failed send or lookup twice. `GROKBOT_REGISTRY=0` turns both off.

- **Failed runs.** T3 can mark a run `failed` when the provider session never opens (for example Antigravity is not signed in). No hook fires then, so the sweep sends the thread's bot one `failed open_failed <provider>: <message>` ping per run (`failed run_failed ...` for a run that started, unless a delivered turn-end or `turn_died` ping already reported that turn), with `harness: "t3-run"`. The first sweep only records failures that already exist. `GROKBOT_RUN_FAILURES=0` turns it off. Details: [docs/hooks.md](docs/hooks.md#failed-t3-runs).

Stop and dead-turn pings are unchanged and still need the marker: a sub-thread's turn ending is reported to its parent thread by T3 itself. Details and risks (T3's database is internal storage): [docs/hooks.md](docs/hooks.md#routing-for-marker-less-threads-and-the-pending-approvals-sweep).

If your threads keep stopping on approval prompts for harmless commands, see [docs/approval-prompts.md](docs/approval-prompts.md).


## Dead turns

A harness that dies mid-turn (crash, killed, machine slept, quota error) never fires Stop, so a turn-start hook records when each turn begins: Claude Code `UserPromptSubmit` (`notify.sh claude-start`), Codex `UserPromptSubmit` (`notify.sh codex-start`) and Antigravity `PreInvocation` (`notify.sh antigravity-start`, first model call of a turn only). It sends nothing and prints nothing (the Antigravity hook prints `{}`, which agy requires). In a marked worktree it adds the worktree to `markers.tsv`, writes the thread's registry row (status `running`, `started_at`, thread id through the usual resolver) and stores a `turn_started` time in the state dir; Stop stores `turn_ended`. The sweep reports a turn that started after its last end, has had no status write for `GROKBOT_STALL_MINUTES` (default 45) and has no harness running in the worktree as `stalled <N>m turn_died <last status>` (`no_status` when the status file is missing), once per dead turn, even when the old status was `done` or `waiting`. If a harness *is* running, the `approval?` rules below apply unchanged (so a quiet `done` thread is still not flagged).

A thread writes `.t3-callback` with its first command, after its first prompt, so that prompt's hook finds no marker. In a T3 worktree (`T3CODE_THREAD_ID` set, or a path under `~/.t3/worktrees/`) the hook leaves a small pending note instead, and the next sweep adopts it once the marker exists (or drops it if the turn ended first, or after 24 hours). Hook runs from other threads start that sweep, so a first-turn death is noticed as long as anything else on the machine runs a hook, or the launchd sweep below is installed. The hook does no network call and no `t3` CLI call beyond what the registry already caches, and does nothing outside marked or T3 worktrees. Interrupting a turn with Esc fires no Stop either; if the harness is then gone you get one `turn_died` ping.

## Actionable status and stall checks

The first word of `.t3-status` controls delivery:

| Word | Action |
| --- | --- |
| `waiting <what>` | Skip. The thread must have its own timer or webhook. |
| `idle` | Send. |
| `needs_input`, `failed` | Always send, even when repeated. |
| `milestone <what>`, `done ...` | Send. |
| `stalled <minutes>m <original status>` | Sweep alert after 45 minutes without status changes or successful pings, if no harness is running. One attempt per status revision. |
| `stalled <N>m turn_died <last status>` | Sweep alert: a turn started (turn-start hook) but never ended (no Stop), and no harness is left in the worktree, for at least 45 minutes. Sent whatever the old status was, `done` and `waiting` included, once per dead turn. Treat it like `failed`. See [dead turns](#dead-turns). |
| `stalled <N>m approval? <original status>` | Sweep alert when a harness *is* running but nothing has changed for N minutes; it may be blocked on an approval prompt. See [the stall fallback](docs/hooks.md#stall-fallback-in-the-sweep). |
| `needs_input approval ...` | The Claude Notification hook sends this mid-turn for each prompt. It leaves the status file unchanged. |
| `failed open_failed <provider>: <message>` | Sweep alert (`harness: "t3-run"`): T3 marked a run failed because the provider session never opened. Once per run; relaunch on another model. Also `failed run_failed ...` for a started run no Stop hook reported. See [Failed T3 runs](docs/hooks.md#failed-t3-runs). |
| `stalled <N>m approval_pending <kind>` | Sweep alert from T3's own list: a request (`command`, `user_input`, ...) has waited N minutes (at least `GROKBOT_APPROVAL_MINUTES`) for a human. Once per request. |
| Any other word | Send for compatibility. This includes `continuing`, `turn_ended_no_status`, and `worktree_missing`. |

Except for `needs_input` and `failed`, a status identical to the last successful
send is skipped. The comparison uses the payload status (up to 2000 bytes),
including trailing newlines. State is stored per worktree in
`~/.grokbot-hooks/state/`. Only an HTTP 2xx response updates the sent status and
clock. Failed requests can be sent again on a later invocation. Skips are logged
as `skip=waiting` or `skip=duplicate` in `notify.log`.

A waiting worktree gets a `stale waiting ...` notification after 7200 seconds
since its last successful ping. If it has never sent a ping, the first observed
waiting status starts the clock. One successful stale ping is sent per unchanged waiting status. A status change
resets this reminder. Stale reminders bypass Stop-hook dedupe.

Every hook invocation starts a background sweep of all known marked worktrees and
missing markers. The current worktree is handled once. `notify.sh --sweep`
runs the same check in the foreground without reading stdin, so launchd waits
for completion. Stop-hook checks remain detached. A sweep reads the current marker
and status files. It does not replay completed work. No check can run while the
machine is off.

A marked worktree with a status other than `done` or `waiting` gets a
`stalled <minutes>m <original status>` ping after `GROKBOT_STALL_MINUTES`
(default `45`). Age starts at the newer of the status file mtime and the last
successful ping. Without a status file, the marker mtime is used. A status edit
or rewrite resets stall dedupe. Stall attempts are stored beside the delivery
cache before POST, so even a failed request is not repeated until status changes.

The sweep uses `pgrep` to select `codex`, `claude`, `claude-code`, `agy`, and
`agent-harness` processes, then `lsof` to read only their current directories.
A directory equal to or inside the worktree suppresses this plain alert. This is cheap
and also protects turns waiting on CI or E2E: they need not consume CPU.
macOS supplies both tools; Linux installations need them too. If either check
fails, the sweep skips the alert. A persistent idle harness in that directory
also suppresses alerts; this check prefers missed alerts to false alarms during
a live turn. Custom harness executable names need to be added to the matcher.

When a harness *is* running in the worktree, the sweep instead sends
`stalled <N>m approval? <original status>` if no file, git or session-log
activity happened for `GROKBOT_STALL_MINUTES`. See
[the stall fallback](docs/hooks.md#stall-fallback-in-the-sweep) for the rules.

For checks when there are no Stop events, an optional launchd example runs every
15 minutes. It is not installed automatically. From this checkout, run these
commands only when you choose to deploy:

```bash
cp "$HOME/.grokbot-hooks/notify.sh" "$HOME/.grokbot-hooks/notify.sh.backup-$(date +%Y%m%d-%H%M%S)"
cp hooks/notify.sh "$HOME/.grokbot-hooks/notify.sh"
chmod 700 "$HOME/.grokbot-hooks/notify.sh"
# Optional periodic sweep:
mkdir -p "$HOME/Library/LaunchAgents"
sed "s|/Users/REPLACE_ME|$HOME|g" examples/com.grokbot.notify-sweep.plist > "$HOME/Library/LaunchAgents/com.grokbot.notify-sweep.plist"
launchctl load "$HOME/Library/LaunchAgents/com.grokbot.notify-sweep.plist"
```

The plist sets PATH for Homebrew tools. Check its absolute script path before
loading it. To change the interval, edit `StartInterval` (seconds).
`GROKBOT_STALE_SECONDS` sets the stale threshold (default `7200`).
`GROKBOT_HOOKS_DIR` overrides the hooks directory; `GROKBOT_STATE_DIR` overrides
only the state directory. Put the tunables in `~/.grokbot-hooks/config` (below) so
launchd sees them too; `GROKBOT_HOOKS_DIR` has to be an environment variable.

Run `python3 tests/notify-http-test.py` for local HTTP payload tests for all three paths.
Run `python3 tests/ask-handoff-test.py` for the optional [Atoll ask handoff hook](docs/ask-handoff.md), with a fake `t3` executable.
Run `bash tests/sync-global-rules-test.sh` for the global rules sync and its installer against a temporary HOME.
Run `bash tests/install-test.sh` for the installer and uninstaller against a temporary HOME.
Run `bash tests/stall-test.sh` for stall watchdog cases.
Run `bash tests/turn-start-test.sh` for the turn-start hook and dead-turn cases.
Run `bash tests/worktree-missing-test.sh` for removed worktrees (merged branch, pull request and thread states).
Run `bash tests/route-test.sh` for sub-thread routing and the pending-approvals sweep.
Run `bash tests/antigravity-test.sh` for the Antigravity hooks and `bash tests/run-failure-test.sh` for the failed-runs sweep.
Run `bash tests/notify-test.sh` (and `tests/registry-test.sh`, `tests/route-test.sh`, `tests/stall-test.sh`, `tests/turn-start-test.sh`, `tests/install-test.sh`, `python3 tests/notify-http-test.py`) for isolated tests with a stub curl. The tests
use temporary HOME, hooks, and state directories and make no real HTTP requests.

## Configuration

Everything works with no configuration. To change a default, copy [examples/config.example](examples/config.example) to `~/.grokbot-hooks/config`. It is a plain `KEY=value` file that is parsed, never run as a shell script, so it cannot execute code; only these keys are read and anything else is ignored. `install.sh` never creates, overwrites or deletes it, and it stays out of the repo.

| Key | Meaning |
| --- | --- |
| `GROKBOT_CLAUDE_DIRS` | Claude config dirs for `install.sh` and `uninstall.sh`, colon separated like `PATH` (spaces are fine). Replaces the auto-detected list entirely (and ignores `GROKBOT_EXTRA_CLAUDE_DIRS`). |
| `GROKBOT_EXTRA_CLAUDE_DIRS` | Same format, added to the auto-detected list (not used when `GROKBOT_CLAUDE_DIRS` is set). |
| `GROKBOT_ANTIGRAVITY_DIRS` | Antigravity gemini dirs for `install.sh` and `uninstall.sh` (the hooks go to `<dir>/config/hooks.json`), colon separated. Replaces the auto-detected list (`~/.gemini` and the T3 Antigravity profile dirs) entirely. |
| `GROKBOT_EXTRA_ANTIGRAVITY_DIRS` | Same format, added to the auto-detected list. |
| `GROKBOT_RUN_FAILURES` | `0` turns off the `failed open_failed` / `failed run_failed` pings for T3 runs that failed without a hook firing ([Failed T3 runs](docs/hooks.md#failed-t3-runs)). |
| `GROKBOT_STALL_MINUTES` | Stall threshold for the sweep (default `45`). |
| `GROKBOT_STALE_SECONDS` | Stale reminder for `waiting` (default `7200`). |
| `GROKBOT_STATE_DIR` | Dedupe and stall state directory. |
| `GROKBOT_REGISTRY` | `0` turns the thread registry and the payload thread fields off. |
| `GROKBOT_SUMMARY_MAX` | Lines in `my_open_threads` (default `8`, `0` leaves it empty). |
| `GROKBOT_T3_CLI` | The `t3` command used to check threads (default `$T3CODE_CLI_PATH`, then `~/.t3/bin/t3`). |
| `GROKBOT_T3_DB`, `GROKBOT_T3_DB_LOOKUP` | T3's state database for the Codex lookup, the sub-thread routing and the pending-approvals sweep; `GROKBOT_T3_DB_LOOKUP=0` never reads it. |
| `GROKBOT_ROUTE_PARENT`, `GROKBOT_ROUTE_PROJECT` | `0` turns off routing a marker-less thread to its parent thread's bot, or to its project's bot. |
| `GROKBOT_APPROVAL_MINUTES` | Minutes a request may wait in T3 before the sweep pings (default `3`, `0` turns the sweep part off). |

Precedence: a real (non-empty) environment variable, then the config file, then the default. `notify.sh`, including `--sweep` under launchd, `install.sh` and `uninstall.sh` all read it.

**Claude config dirs.** By default the installer touches `~/.claude`, `$CLAUDE_CONFIG_DIR` if set, and every other `~/.claude-*` directory that contains a `settings.json`, each once. Symlinked `~/.claude-*` entries, files, and names that look like backups (`*.bak*`, `*.backup*`, `*.old`, `*.orig`) are skipped, and only existing directories are used. If you run Claude Code with one `CLAUDE_CONFIG_DIR` per provider or account and the dirs live elsewhere, list them in `GROKBOT_EXTRA_CLAUDE_DIRS`. Run `./uninstall.sh` with the same config to remove the hooks from the same dirs.

## Design decisions

**Harness-agnostic.** There is one script. Each harness gets one config line that calls it with its own name (`notify.sh codex`, `notify.sh claude`). Adding another harness that has a turn-end hook means adding one more line, not another script.

**Opt-in per worktree.** The script does nothing unless the worktree root contains a [marker file](#marker-and-status-files). The one exception is an approval prompt (or a pending approval in T3) in a thread that a bot's own thread delegated or launched: it is routed to that bot, because a blocked thread cannot write its own marker. Bots write that file as the first step of a brief. Your own Codex or Claude Code sessions never have it, so they never trigger anything. The marker is excluded through the repo's `info/exclude`, so it never shows up in `git status` or gets committed.

**The agent writes its status to a file.** Before ending each turn the agent overwrites `.t3-status` with a status word and a short note. The script reads that file. It does not parse harness transcripts, which differ between harnesses and change between versions.

**It survives a removed or switched worktree.** Every run that finds a marker records the worktree and bot in `~/.grokbot-hooks/markers.tsv`. If a later turn ends in a known worktree whose marker is gone, the bot is still notified, with the status `worktree_missing`. When the sweep finds the directory gone, it stays quiet if the removal was on purpose (thread settled or archived, branch merged, or pull request merged or closed; needs `gh` for the last one) and reports it otherwise: see [removed worktrees](docs/hooks.md#removed-worktrees-only-open-work-is-reported). Runs with no marker and no record are always logged as `no-marker <path>`, so a missed callback shows up in the log instead of failing silently.

**The hook fires whether or not the agent remembers.** The hook is run by the harness, not by the agent. If the agent forgets to write a status, the payload says `turn_ended_no_status` and the bot reads the thread to find out what happened. You still get woken up.

**One webhook and one key per bot.** Each bot has its own routine, URL and key, stored in its own `~/.grokbot-hooks/<bot>.env`. The marker names the bot, so the callback goes to the bot that launched the thread and no other.

**Secrets stay in files on the machine.** Webhook URLs, keys and OpenBot signing secrets live only in chmod 600 files under a chmod 700 directory, entered through a hidden prompt. They never go into briefs, prompts, chat or logs. The log records the HTTP status code only. In OpenBot mode the secret, URL and signature are also kept out of process arguments (see [OpenBot webhooks](#openbot-webhooks)).

**A quiet backup check.** If a turn never ends, because the harness crashed or the machine went offline, no hook fires. Each bot keeps a low-frequency backup check (for example every hour or two) that looks at its open threads and stays silent unless something is stuck.

**One thread per task, and threads don't delete their own worktree.** A harness session keeps the working directory it started in. If you reuse a thread for a new task in a new worktree, its turns still end in the old path, so the hook looks for the marker in the wrong place. And a thread that runs `git worktree remove` on its own worktree deletes the marker before its turn ends. The bot removes the worktree after the thread's final turn instead. See [docs/grokbot-side.md](docs/grokbot-side.md).

**Use full-access threads for bot work.** A thread in approval-required mode that stops on a permission prompt has not ended its turn, so Stop does not fire, and the bot cannot approve the prompt. The `Notification` (Claude) hook pings the bot with `needs_input approval ...` while the prompt is open so a human hears about it. The Codex `PermissionRequest` hook only logs locally; T3's own list of pending requests is reported as `stalled <N>m approval_pending <kind>` after 3 minutes, and the stall sweep sends `stalled <N>m approval? ...` as a fallback. Bots should still launch full-access threads in a worktree. See [approval-prompt pings](docs/hooks.md#approval-prompt-pings).

## Limits

- The hook only tells you that a turn ended. Everything else comes from reading the thread through the MCP.
- `last_message` uses `last_assistant_message` when supplied by either harness.
- `session_id`, `transcript_path`, and `cwd` come from Stop input. They are empty
  for sweeps; see [the payload schema](docs/hooks.md#payload).
- `worktree_missing` only works for worktrees the hook has seen with a marker at least once. A worktree removed before its first turn ended is reported as `no-marker`, and only the backup check finds it.
- `notify.log` now gets a `no-marker` line for every turn of your own sessions too. It is rotated once at about 1 MB (`notify.log.1`), so it stays small.
- The script sends the callback in the background and does not retry. If the POST fails, `notify.log` shows `http=000` or the error code, and the backup check catches the thread later.

## License

MIT. See [LICENSE](LICENSE).
