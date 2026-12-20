# Optional Atoll ask handoff hooks

A long ask wait can make an old thread expensive to resume. These standalone
hooks let the asker's local `atoll-runner` finish an approved action without a
model, or start a fresh T3 thread with a short handoff and the answer.

Nothing is installed or enabled by this change. Atoll core and `atoll-runner`
must add their separate integration. Atoll's `ask_handoff` toggle is off by
default. The runner must keep the existing `t3 thread send <threadId> -` path
when the feature is off. A delivery needs `ask.resume_mode: "fresh"`, a nonempty
`ask.handoff`, and `routing.harness: "t3"` to use the fresh thread path. An ask
without these fields keeps the current behavior.

## Agent flow

Use [the agent skill](../skills/atoll-ask-handoff/SKILL.md) before waiting. Write
a handoff of at most 4000 characters with decisions, state, and the exact next
step. Include the branch, PR, and worktree when relevant. Do not include secrets.
An optional action needs a precise question and answer option:

```json
{
  "handoff": "PR 7 is ready on branch example. Next: report the merge result.",
  "on_approve": {
    "type": "merge_pr",
    "repo": "DoubleDipCode/grokbot-t3-bridge",
    "number": 7,
    "merge_method": "squash",
    "head_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "when": {"question_id": "merge", "option": "yes"}
  }
}
```

Send these fields with the ask using the supported Atoll client. This adapter
does not add ask-create flags to that client. Once the ask is saved, write
`.t3-status` as `needs_input atoll-ask <url>`. Call the T3 tool
`t3_thread_organize` with action `settle` on the current thread, then end the
turn. Settle takes effect at turn end. The T3 CLI has no settle command.

## Local runner hook contract

Only the asker's local runner executes actions, with that machine's `gh` login.
Atoll has no GitHub credentials. Use authenticated, server-stored ask data; do
not use fields supplied directly by an answerer as an action. The runner must
enforce the feature toggle, claim each action once, and retain its result before
delivery. These scripts are stateless: they do not provide replay deduplication
or atomic delivery claims. Do not repeat a script action after a lost response
without checking its effects. Reconcile an uncertain T3 launch before retrying.

1. For an enabled ask's prepared action, call
   `scripts/atoll-ask-action --file <input.json>` (or send JSON on stdin).
   Input is an object with `on_approve` and `answers`, as in the example above
   plus `"answers": {"merge": "yes"}`. Answers also accept a list of
   `{"question_id":"merge","option":"yes"}` entries. Duplicate keys, duplicate
   question IDs, empty question IDs, and extra list-entry fields fail validation.
   A single list-entry object outside a list is rejected as ambiguous. Only the
   answer for `when.question_id` must be a string; other questions can contain
   any JSON value. A missing when-question answer skips the action.
2. Read exactly one JSON output line: `{"type":"merge_pr","status":"succeeded",
   "detail":"action completed"}`. A missing or invalid action type is `null`.
   Report these fields back to Atoll's ask action endpoint through the runner's
   existing authenticated client, and set `reported_at` there. This hook does
   not send an HTTP request. Runtime refusals and command failures use `failed`;
   denied actions use `not_allowed`; no action or a nonmatching answer uses
   `skipped`. Malformed input exits **2** with `failed` and runs no commands;
   ordinary results exit **0**. A mismatch says `answer was not yes`. Command
   timeouts retain the action type and report `failed` with `outcome unknown
   (timeout); reconcile before retrying`. Command launch errors also retain the
   type, exit **0**, and report `failed` with a short `local setup error` detail.
   If the field mapping cannot be loaded, failures use the standard output names.
3. Before the normal thread send, call `scripts/atoll-ask-resume` with the
   complete delivery payload (stdin or `--file`). For example:

   ```json
   {
     "routing": {"harness":"t3", "thread_id":"old-thread-id"},
     "ask": {
       "id":"ask-id", "url":"https://atoll.example/ask-id", "issue":"AP-8474",
       "resume_mode":"fresh", "handoff":"Continue from this saved state.",
       "answers":{"merge":"no"},
       "action":{"type":"merge_pr", "status":"skipped", "detail":"answer was not yes"}
     }
   }
   ```

   The hook prints one JSON decision line. Exit **0** means handled: the runner
   **must not wake the old thread**. Exit **3** means the launch is uncertain:
   **do not resend**; alert a human and reconcile the launch before retrying.
   It prints `{"handled":"uncertain","detail":"...","thread_id":"old-thread-id"}`.
   Any other exit code (**10**, **2**, or an unexpected code) means use today's
   `t3 thread send` path and log the detail. Exit **10** is reserved for decisions
   made before calling `thread start`; exit **2** reports input or unexpected
   errors before that call. Once `thread start` is invoked, a nonzero result,
   timeout, or exception returns **3**. Successful handled output includes
   `settle_old_thread` with the old thread ID; this records the agent convention,
   it does not settle via CLI.

An action with status `succeeded` completes the flow with no model and no T3
commands. Every other action state, or an absent action, starts a fresh thread.
The hook reads `thread.projectId` from `t3 thread show <thread_id> --json`.
If that project cannot be found or model routing is unusable, it exits 10.
The hook uses the first entry in `roles.planning.order` from
`~/.agents/model-routing.json` and calls:

```text
t3 thread start --provider <instanceId> --model <model> --option <id>=<value> ... --title "Resume <ask id or issue>" <projectId> -
```

The brief goes on stdin. It includes the handoff, answers, action result, and
old thread reference. Untrusted data uses fences longer than any backtick run
inside it. The fresh agent is told to read the old thread only if needed and to
write `.t3-status` before its turn ends. A new thread uses the project's default
workspace; the handoff must identify an existing branch or worktree to continue.

## Policy and field mapping

All Atoll payload keys and enum values are in
[`config/ask-handoff-fields.json`](../config/ask-handoff-fields.json). Both hooks
load it through a shared stdlib helper. `ATOLL_ASK_FIELDS_FILE` selects another
mapping; preserve the semantic keys on the left and change wire names on the
right. Local policy keys, T3 CLI output keys, GitHub output keys, and model
routing file keys are separate schemas, not Atoll payload names.

[`config/standing-oks.json`](../config/standing-oks.json) holds the local standing
OKs recorded on 2026-12-07/15. Repository matches are exact and case-sensitive:
`DoubleDipCode/runner-fleet`, `DoubleDipCode/runners-menu-bar`,
`DoubleDipCode/grokbot-t3-bridge`, and `DoubleDipCode/model-routing-menu-bar`.
No scripts are enabled. A `run_script` action has `type`, `name`, and `when`;
the name must be in `run_script.scripts`, a map to absolute executable paths.
The script receives no payload arguments. It runs without a shell, with a
600-second timeout. Only enable scripts that are safe for unattended execution.
`ATOLL_ASK_STANDING_OKS` overrides the policy file. A missing or invalid policy
denies all actions, including when only one entry is invalid.

Merge actions only permit squash. They read the PR first, refuse changed heads,
drafts, and non-open PRs, then run `gh pr merge <n> --repo <repo> --squash
--match-head-commit <sha>`. They never pass `--admin` or `--auto`. GitHub's normal
permissions and branch protections still apply. `gh` stderr is limited to 300
characters in a failure detail; script stdout and stderr are not reported.

## Dry run and testing

Both hooks accept `--dry-run`. The action hook validates the payload, checks the
allowlist, and reads the PR, but does not merge or run an approved script. It
returns `skipped` with the command it would run. The resume hook reads the old
thread and model routing, but does not start a thread. Its exit 0 is a simulated
handled decision: **do not use dry-run as a live runner hook**.

`ATOLL_ASK_GH` selects the `gh` executable. The T3 selection order is
`ATOLL_ASK_T3`, `ATOLL_T3_PATH`, `~/.t3/bin/t3` if it exists, then `t3` on PATH.
`ATOLL_ASK_MODEL_ROUTING` selects a model routing file. Use overrides with fake
executables for local tests:

```bash
python3 tests/ask-handoff-test.py
```

No real merge, script action, network request, or T3 launch occurs in the tests.
