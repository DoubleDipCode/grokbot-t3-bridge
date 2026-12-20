# Agent instructions

## Standing merge OK (Anton, 2026-12-07 and 2026-12-15)

Anton has given a standing OK to squash-merge PRs in this repository after he answers "yes" to an Atoll ask.

- When you ask "may I merge PR #N?", put a handoff and a prepared `on_approve` action on the ask: `{type: "merge_pr", repo: "<this repo>", number: N, merge_method: "squash", head_sha: "<current PR head>"}`, plus `when` = the question id and the yes option.
- The local atoll-runner then merges with no model: squash only, no admin override, and it refuses if the PR head moved since the ask. See `docs/ask-handoff.md` in DoubleDipCode/grokbot-t3-bridge.
- This OK covers only a "yes" answer to that ask. It does not cover deploys, releases, force pushes or admin merges.
