# Optional Atoll ask handoff hook

A long ask wait can make an old thread expensive to resume. This standalone
hook can start a fresh T3 thread with a short handoff and the answer. If Anton
chooses "Settle thread", it handles the answer without waking any thread.

Nothing is installed or enabled by this change. Atoll core and `atoll-runner`
must add their separate integration. Atoll's `ask_handoff` toggle is off by
default. The runner must keep the existing `t3 thread send <threadId> -` path
when the feature is off. Without a handoff, the existing flow stays in use
unless the delivery explicitly asks to settle or supplies Anton's message in
`same_thread` mode.

## Agent flow

Use [the agent skill](../skills/atoll-ask-handoff/SKILL.md) before waiting. Write
a handoff under 4000 characters with decisions, current state, and the exact
next step. Include the branch, PR, and worktree when relevant. Include no secrets.
Save it in the ask through the supported Atoll client. This adapter does not
add ask-create flags to that client.

Once the ask is saved, write `.t3-status` as `needs_input atoll-ask <url>`.
When the handoff is set, call the T3 tool `t3_thread_organize` with action
`settle` on the current thread, then end the turn. Settle takes effect at
turn end. The answer then starts a fresh thread with the handoff and answer,
or starts no thread if Anton chooses "Settle thread".

The T3 CLI has no settle/archive command. The waiting thread already settled
itself through the tool convention. The delivery hook records that decision;
it does not settle or archive the old thread through the CLI.

## Local runner hook contract

For an enabled delivery, call `scripts/atoll-ask-resume` before the normal
thread send. Send the complete JSON payload on stdin or use `--file <input.json>`:

```json
{
  "routing": {"harness":"t3", "thread_id":"old-thread-id"},
  "ask": {
    "id":"ask-id", "url":"https://atoll.example/ask-id", "issue":"AP-8474",
    "resume_mode":"fresh", "resolution":"continue",
    "handoff":"Continue from this saved state.",
    "message":"Use my revised plan for the next step.",
    "answers":{"next_step":"Report the result."},
    "action_link":{"url":"https://example.com/review", "label":"Open review"}
  }
}
```

`ask.action_link` is display-only. The hook ignores it completely, including
unexpected shapes. It does not validate it, use its URL, or put it in the brief.

The hook prints exactly one JSON decision line:

- Exit **0** means handled. The runner **must not send to the old thread**.
- Exit **3** means a launch or send is uncertain. **Do not resend**; a human must
  reconcile the delivery before any retry. Output is
  `{"handled":"uncertain","detail":"...","thread_id":"old-thread-id"}`.
- Any other exit code (**10**, **2**, or an unexpected code) means keep today's
  `t3 thread send` behavior and log the detail. Exit **10** is a fallback
  decision before `thread start` or `thread send`; exit **2** is malformed input
  or an error before those calls. Once either delivery command is invoked, a
  nonzero result, timeout, or exception returns **3**. An uncertain same-thread
  send also includes `"decision":"same_thread_message"`.

The hook makes these decisions in order:

1. No `ask` block, or `routing.harness` other than `"t3"`: exit **10**.
2. Validate the delivery. An ask and its routing must be objects. When present,
   `resolution` must be `"continue"` or `"settle"`, and `resume_mode` must be
   `"fresh"` or `"same_thread"`. A present handoff must be a string of at most
   4000 characters. `message` may be absent or null. A non-null message must be
   a string of at most 8000 characters; empty or whitespace-only strings mean
   no message. A routing thread ID must be a nonempty string containing
   letters, digits, colons, dots, underscores, or hyphens, starting with a letter
   or digit. Bad shapes, invalid values, and invalid JSON exit **2**.
3. `resolution: "settle"`: exit **0** with
   `{"handled":true,"decision":"settle","settle_thread":"old-thread-id"}`.
   This works with or without a handoff and makes no T3 call. The old thread
   is not woken. An absent resolution means `"continue"`.
4. Continue with `"same_thread"` and a message: send that message to the old
   thread with `t3 thread send <thread_id> -`. Stdin contains Anton's exact
   message, then `Answers: <compact JSON>` on a new line if answers are present.
   Exit **0** on success with
   `{"handled":true,"decision":"same_thread_message"}`. The runner must not
   send again. This path needs no handoff, project lookup, or model routing.
5. Continue with a mode other than `"fresh"`, or a missing, empty, or whitespace
   handoff: exit **10**. A message does not change the fresh-mode fallback when
   there is no handoff.
6. Continue with `"fresh"` and a handoff: look up the project and start a fresh
   thread. Successful output includes `settle_old_thread` with the old thread
   ID. This records the agent convention; it does not settle through the CLI.

| Valid delivery after validation | Result |
| --- | --- |
| `resolution: "settle"`, with or without message/handoff | **0**, no T3 call |
| `same_thread`, with message, with or without chosen options | Send message then answers; **0** on success, **3** if uncertain |
| `same_thread`, no message, including option-only answers | **10**, no T3 call |
| `fresh`, with handoff, with or without message/options | Launch with handoff, message if present, then answers |
| `fresh`, no handoff, with or without message/options | **10**, no T3 call |
| Absent mode | **10**, no T3 call |

`ask.message` is Anton's own instruction for the resumed work. It can appear
with or without a chosen option. Chosen options are the per-question values in
`ask.answers`; the message does not replace or alter them.

Answers accept an object keyed by question ID or a list of
`{"question_id":"next_step","option":"Report the result."}` entries. Any JSON
value is allowed per question. Answers are included after the message in the
fresh brief or same-thread prompt. Duplicate JSON keys, duplicate question IDs,
empty question IDs, and extra list-entry
fields fail validation. A single list-entry object outside a list is rejected
as ambiguous. Missing answers default to an empty object.

The hook reads `thread.projectId` from `t3 thread show <thread_id> --json`.
If that project cannot be found or model routing is unusable, it exits **10**.
It uses the first entry in `roles.planning.order` from
`~/.agents/model-routing.json` and calls:

```text
t3 thread start --provider <instanceId> --model <model> --option <id>=<value> ... --title "Resume <ask id or issue>" <projectId> -
```

The brief goes on stdin. It contains a header, the old thread ID, ask references,
the handoff, Anton's message if present, answers, and
`Write .t3-status before your turn ends.` The message section is labelled
"Anton's message" and identifies it as his instruction for the resumed work.
Absent or null messages keep the existing handoff-and-answers brief. Untrusted
data uses fences longer than any backtick run inside it. The fresh agent is
told to read the old thread only if needed. A new thread uses the project's
default workspace; the handoff must identify the branch or worktree to continue.

The hook is stateless. The runner must enforce the feature toggle and provide
delivery deduplication. Reconcile uncertain launches or sends before retrying.

## Field mapping

All Atoll payload keys and enum values are in
[`config/ask-handoff-fields.json`](../config/ask-handoff-fields.json). The hook
loads it through a shared stdlib helper. `ATOLL_ASK_FIELDS_FILE` selects another
mapping; preserve the semantic keys on the left and change wire names on the
right. This includes `message`, `resolution` and its values. T3 CLI output keys
and model routing file keys are separate schemas.

## Dry run and testing

`--dry-run` reads the old thread and model routing for a fresh continuation,
but does not start a thread. In same-thread mode with a message it prints the
command and prompt in the JSON detail and makes no T3 call. A settle decision
still makes no T3 call. Exit **0** is a simulated handled decision:
**do not use dry-run as a live hook**.

The T3 selection order is `ATOLL_ASK_T3`, `ATOLL_T3_PATH`, `~/.t3/bin/t3` if it
exists, then `t3` on PATH. `ATOLL_ASK_MODEL_ROUTING` selects a model routing file.
Use overrides with a fake executable for local tests. Run test files separately:

```bash
python3 tests/ask-handoff-test.py
python3 tests/atoll-test.py
```

The tests make no network requests or real T3 launches.
