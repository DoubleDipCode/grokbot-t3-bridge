#!/bin/bash
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
unset T3CODE_THREAD_ID T3CODE_CLI_PATH T3CODE_HOME GROKBOT_T3_CLI GROKBOT_T3_DB GROKBOT_REGISTRY
export HOME="$TMP/home" GROKBOT_HOOKS_DIR="$TMP/hooks" GROKBOT_STATE_DIR="$TMP/state"
export GROKBOT_STALE_SECONDS=7200 CALLS="$TMP/calls"
mkdir -p "$HOME" "$GROKBOT_HOOKS_DIR" "$TMP/bin" "$TMP/work"
cp "$REPO/hooks/registry-lib.sh" "$GROKBOT_HOOKS_DIR/"
git -C "$TMP/work" init -q
printf 'test\n' > "$TMP/work/.t3-callback"
printf 'GROKBOT_WEBHOOK_URL=http://test.invalid\n' > "$GROKBOT_HOOKS_DIR/test.env"
cat > "$TMP/bin/curl" <<'STUB'
#!/bin/bash
while [ "$#" -gt 0 ]; do
  if [ "$1" = --data ]; then
    printf '%s\n' "$2" | jq -c . >> "$CALLS"
    break
  fi
  shift
done
if [ -n "${PAUSE_CURL:-}" ]; then
  printf '%s\n' "$PPID" > "$PAUSE_CURL/owner"
  while [ ! -f "$PAUSE_CURL/release" ]; do sleep 0.02; done
fi
printf 200
STUB
chmod +x "$TMP/bin/curl"
export PATH="$TMP/bin:$PATH"
touch "$CALLS"
run() {
  local before i after
  before=$(grep -c worker-complete "$GROKBOT_HOOKS_DIR/notify.log" || true)
  if [ "${1:-}" = sweep ]; then
    bash "$REPO/hooks/notify.sh" --sweep
  else
    printf '%s' "$1" > "$TMP/work/.t3-status"
    jq -n --arg cwd "$TMP/work" '{cwd:$cwd}' | bash "$REPO/hooks/notify.sh" test
  fi
  for ((i=0; i<300; i++)); do
    after=$(grep -c worker-complete "$GROKBOT_HOOKS_DIR/notify.log" || true)
    if [ "$after" -gt "$before" ]; then return; fi
    sleep 0.02
  done
  echo 'FAIL: worker did not finish' >&2; exit 1
}
count() { [ "$(wc -l < "$CALLS" | tr -d ' ')" = "$1" ] || { echo "FAIL: expected $1 sends"; exit 1; }; }
touch "$GROKBOT_HOOKS_DIR/notify.log"
run 'waiting on CI'; count 0
run idle; count 1
run 'done PR'; count 2
run 'done PR'; count 2
run 'needs_input question'; count 3
run 'needs_input question'; count 4
run 'failed build'; run 'failed build'; count 6
run 'unknown status'; count 7
run 'milestone build'; count 8
run $'done PR\n'; count 9
run 'done PR'; count 10
run 'waiting on CI'; count 10
# Change only the stored clock; no sleep of two hours is needed.
for state in "$GROKBOT_STATE_DIR"/*.json; do
  jq '.clock -= 3' "$state" > "$state.tmp"; mv "$state.tmp" "$state"
done
export GROKBOT_STALE_SECONDS=2
run sweep; count 11
jq -e 'select(.status == "stale waiting on CI")' "$CALLS" >/dev/null
export GROKBOT_STALE_SECONDS=7200
run sweep; count 11
rm "$TMP/work/.t3-callback"
# GROKBOT_SKIP_WORKTREE_MISSING=1: no ping from sweeps or turn ends, one log line per worktree.
cp "$GROKBOT_HOOKS_DIR/test.env" "$TMP/test.env.orig"
printf 'GROKBOT_SKIP_WORKTREE_MISSING=1\n' >> "$GROKBOT_HOOKS_DIR/test.env"
run sweep; run sweep; run 'done after cleanup'; count 11
[ "$(grep -c 'test worktree_missing skipped ' "$GROKBOT_HOOKS_DIR/notify.log")" = 1 ] || { echo 'FAIL: worktree_missing skip not logged exactly once'; exit 1; }
[ "$(find "$GROKBOT_STATE_DIR" -name '*.wm-skipped' | wc -l | tr -d ' ')" = 1 ] || { echo 'FAIL: wm-skipped state file'; exit 1; }
# Any other value, or no line (the default), sends as before.
cp "$TMP/test.env.orig" "$GROKBOT_HOOKS_DIR/test.env"
printf 'GROKBOT_SKIP_WORKTREE_MISSING=0\n' >> "$GROKBOT_HOOKS_DIR/test.env"
run sweep; count 12
cp "$TMP/test.env.orig" "$GROKBOT_HOOKS_DIR/test.env"
jq -e 'select(.status | startswith("worktree_missing "))' "$CALLS" >/dev/null
run sweep; count 12
# A crashed lock holder must not block later runs.
perl -MFcntl=:flock -e '
  open my $lock, ">>", $ARGV[0] or die;
  flock($lock, LOCK_EX) or die;
  open my $ready, ">", $ARGV[1] or die;
  close $ready;
  sleep 30;
' "$GROKBOT_STATE_DIR/lock" "$TMP/locked" &
holder=$!
for ((i=0; i<300; i++)); do
  [ -f "$TMP/locked" ] && break
  sleep 0.02
done
[ -f "$TMP/locked" ]
kill -KILL "$holder"
wait "$holder" 2>/dev/null || true
# A leftover lock file is harmless; concurrent workers must send only once.
printf 'test\n' > "$TMP/work/.t3-callback"
printf 'done concurrent' > "$TMP/work/.t3-status"
completed=$(grep -c worker-complete "$GROKBOT_HOOKS_DIR/notify.log")
target=$((completed + 8))
for ((i=0; i<8; i++)); do
  jq -n --arg cwd "$TMP/work" '{cwd:$cwd}' | bash "$REPO/hooks/notify.sh" test
done
for ((i=0; i<300; i++)); do
  [ "$(grep -c worker-complete "$GROKBOT_HOOKS_DIR/notify.log")" -ge "$target" ] && break
  sleep 0.02
done
[ "$(grep -c worker-complete "$GROKBOT_HOOKS_DIR/notify.log")" -ge "$target" ]
count 13
# Kill the actual worker during an HTTP request. Its curl child must retain
# the inherited lock until the request ends, even though no cache can be saved.
export PAUSE_CURL="$TMP/pause"
mkdir "$PAUSE_CURL"
printf 'done interrupted' > "$TMP/work/.t3-status"
jq -n --arg cwd "$TMP/work" '{cwd:$cwd}' | bash "$REPO/hooks/notify.sh" test
for ((i=0; i<300; i++)); do
  [ -f "$PAUSE_CURL/owner" ] && break
  sleep 0.02
done
[ -f "$PAUSE_CURL/owner" ]
kill -KILL "$(cat "$PAUSE_CURL/owner")"
if perl -MFcntl=:flock -e '
  open my $lock, ">>", $ARGV[0] or die;
  exit(flock($lock, LOCK_EX | LOCK_NB) ? 0 : 1);
' "$GROKBOT_STATE_DIR/lock"; then
  echo 'FAIL: interrupted request lost its lock'; exit 1
fi
touch "$PAUSE_CURL/release"
unset PAUSE_CURL
run 'done interrupted'
for ((i=0; i<300; i++)); do
  [ "$(wc -l < "$CALLS" | tr -d ' ')" = 15 ] && break
  sleep 0.02
done
bash "$REPO/hooks/notify.sh" --sweep
count 15

# ---- Approval prompts: claude-notify and codex-permission --------------------------------
printf 'test\n' > "$TMP/work/.t3-callback"
printf 'milestone build running' > "$TMP/work/.t3-status"
mkdir -p "$TMP/work/sub/dir"
approve() {   # approve <mode> <json>: waits for the backgrounded ping to finish
  local before i
  before=$(grep -c worker-complete "$GROKBOT_HOOKS_DIR/notify.log" || true)
  printf '%s' "$2" | bash "$REPO/hooks/notify.sh" "$1"
  for ((i=0; i<300; i++)); do
    [ "$(grep -c worker-complete "$GROKBOT_HOOKS_DIR/notify.log" || true)" -gt "$before" ] && return
    sleep 0.02
  done
  echo "FAIL: $1 ping did not finish" >&2; exit 1
}
before_total=$(wc -l < "$CALLS" | tr -d ' ')
total() { [ "$(wc -l < "$CALLS" | tr -d ' ')" = "$((before_total + $1))" ] || { echo "FAIL: expected $1 new sends, have $(( $(wc -l < "$CALLS" | tr -d ' ') - before_total ))"; exit 1; }; }
last() { tail -n 1 "$CALLS" | jq -r "$1"; }
# Fake transcript whose last tool_use is the command waiting for approval.
printf '%s\n' '{"type":"user","message":{"content":"hi"}}' \
  '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Bash","input":{"command":"npm publish --dry-run","description":"Publish"}}]}}' \
  > "$TMP/transcript.jsonl"
approve claude-notify "$(jq -n --arg cwd "$TMP/work/sub/dir" --arg t "$TMP/transcript.jsonl" \
  '{cwd:$cwd,session_id:"s1",transcript_path:$t,hook_event_name:"Notification",notification_type:"permission_prompt",message:"Claude needs your permission to use Bash"}')"
total 1
[ "$(last .status)" = 'needs_input approval Bash: npm publish --dry-run' ] || { echo "FAIL: claude summary: $(last .status)"; exit 1; }
[ "$(last .harness)" = claude-notify ] && [ "$(last .session_id)" = s1 ] || { echo 'FAIL: claude identity'; exit 1; }
[ "$(basename "$(last .worktree)")" = work ] || { echo 'FAIL: parent marker lookup'; exit 1; }
# No dedupe: the identical prompt pings again. Without a transcript the message is the summary.
approve claude-notify "$(jq -n --arg cwd "$TMP/work" \
  '{cwd:$cwd,notification_type:"permission_prompt",message:"Claude needs your permission to use Bash"}')"
total 2
[ "$(last .status)" = 'needs_input approval Claude needs your permission to use Bash' ] || { echo "FAIL: message summary: $(last .status)"; exit 1; }
# Older Claude versions send no notification_type.
approve claude-notify "$(jq -n --arg cwd "$TMP/work" '{cwd:$cwd,message:"Claude needs your permission to use Edit"}')"
total 3
# Not about approval: ignored (idle_prompt, auth_success, legacy idle text).
for payload in \
  '{"notification_type":"idle_prompt","message":"Claude is waiting for your input"}' \
  '{"notification_type":"auth_success","message":"Authenticated"}' \
  '{"message":"Claude is waiting for your input"}'; do
  printf '%s' "$payload" | jq --arg cwd "$TMP/work" '. + {cwd:$cwd}' | bash "$REPO/hooks/notify.sh" claude-notify
done
sleep 1
total 3
# .t3-status is never touched.
[ "$(cat "$TMP/work/.t3-status")" = 'milestone build running' ] || { echo 'FAIL: status file changed'; exit 1; }
# Elicitation counts as input.
approve claude-notify "$(jq -n --arg cwd "$TMP/work" '{cwd:$cwd,notification_type:"elicitation_dialog",message:"Form open\nline two"}')"
total 4
[ "$(last .status)" = 'needs_input approval Form open
line two' ] && { echo 'FAIL: newline kept'; exit 1; }
[ "$(last .status)" = 'needs_input approval Form open line two' ] || { echo "FAIL: newline collapse: $(last .status)"; exit 1; }
# Codex PermissionRequest: one local log line, nothing sent, no state or status written, exit 0.
# codex_perm <json> [thread id]: synchronous; the log line is written before the hook exits.
codex_perm() {
  local out rc
  out="$(printf '%s' "$1" | env ${2:+T3CODE_THREAD_ID="$2"} bash "$REPO/hooks/notify.sh" codex-permission)"; rc=$?
  [ "$rc" = 0 ] && [ -z "$out" ] || { echo "FAIL: codex-permission rc=$rc out=$out"; exit 1; }
}
files_snapshot() { { find "$GROKBOT_STATE_DIR" "$GROKBOT_HOOKS_DIR" "$TMP/work" "$TMP/other" -path '*/.git' -prune -o -type f ! -name notify.log -print 2>/dev/null || true; } | sort | while IFS= read -r f; do printf '%s %s\n' "$(shasum < "$f")" "$f"; done; }
state_before="$(files_snapshot)"
log_before=$(grep -c 'codex-permission local-only' "$GROKBOT_HOOKS_DIR/notify.log" || true)
codex_perm "$(jq -n --arg cwd "$TMP/work" \
  '{cwd:$cwd,session_id:"c1",hook_event_name:"PermissionRequest",tool_name:"Bash",tool_input:{command:"rm -rf build SECRET_TOKEN=abc123",description:"Remove the build dir"}}')" tid-perm-1
codex_perm "$(jq -n --arg cwd "$TMP/work" \
  '{cwd:$cwd,hook_event_name:"PermissionRequest",tool_name:"mcp__t3_code_direct__delegate_task",tool_input:{task:"private brief text"}}')" tid-perm-2
# No marker anywhere, odd tool name, no thread id, broken JSON: still only a log line.
mkdir "$TMP/other" && git -C "$TMP/other" init -q
codex_perm "$(jq -n --arg cwd "$TMP/other" '{cwd:$cwd,tool_name:"Bash;$(id)\nsecond line",tool_input:{command:"ls"}}')"
codex_perm 'not json at all'
# A removed marker with a map entry does not ping either.
rm "$TMP/work/.t3-callback"
codex_perm "$(jq -n --arg cwd "$TMP/work" '{cwd:$cwd,tool_name:"Bash",tool_input:{command:"ls"}}')"
printf 'test\n' > "$TMP/work/.t3-callback"
sleep 1                                  # a stray background sender would show up here
total 4
[ "$(grep -c 'codex-permission local-only' "$GROKBOT_HOOKS_DIR/notify.log")" = "$((log_before + 5))" ] || { echo 'FAIL: codex-permission log lines'; exit 1; }
grep -q 'codex-permission local-only tool=Bash thread=tid-perm-1$' "$GROKBOT_HOOKS_DIR/notify.log" || { echo 'FAIL: codex log line'; exit 1; }
grep -q 'codex-permission local-only tool=mcp__t3_code_direct__delegate_task thread=tid-perm-2$' "$GROKBOT_HOOKS_DIR/notify.log" || { echo 'FAIL: delegate_task log line'; exit 1; }
grep -q 'codex-permission local-only tool=Bashid thread=none$' "$GROKBOT_HOOKS_DIR/notify.log" || { echo 'FAIL: tool name not sanitized'; exit 1; }
grep -q 'codex-permission local-only tool=none thread=none$' "$GROKBOT_HOOKS_DIR/notify.log" || { echo 'FAIL: bad JSON log line'; exit 1; }
! grep -q 'SECRET_TOKEN\|abc123\|rm -rf\|Remove the build\|private brief\|codex-permission no-marker\|codex-permission bot=' "$GROKBOT_HOOKS_DIR/notify.log" || { echo 'FAIL: codex details logged or routed'; exit 1; }
# The marker map, registry, state and approval files and the worktrees are byte for byte the same
# (the removed-and-restored .t3-callback has the same content).
[ "$(files_snapshot)" = "$state_before" ] || { echo 'FAIL: codex-permission wrote files'; diff <(echo "$state_before") <(files_snapshot); exit 1; }
[ "$(cat "$TMP/work/.t3-status")" = 'milestone build running' ] || { echo 'FAIL: codex-permission touched the status file'; exit 1; }
# Positive control: Claude Notification still sends after the Codex prompts.
approve claude-notify "$(jq -n --arg cwd "$TMP/work" '{cwd:$cwd,notification_type:"permission_prompt",message:"Claude needs your permission to use Bash"}')"
total 5
[ "$(last .harness)" = claude-notify ] || { echo 'FAIL: claude-notify after codex'; exit 1; }

# ---- Sweep stall fallback ------------------------------------------------------------------
before_total=$(wc -l < "$CALLS" | tr -d ' ')
export GROKBOT_STALL_MINUTES=45
ln -s /bin/sleep "$TMP/bin/claude"
( cd "$TMP/work" && exec "$TMP/bin/claude" 300 </dev/null >/dev/null 2>&1 ) &
fake_harness=$!
trap 'kill "$fake_harness" 2>/dev/null || true; rm -rf "$TMP"' EXIT
for ((i=0; i<100; i++)); do
  /usr/sbin/lsof -a -d cwd -Fn -p "$fake_harness" 2>/dev/null | grep -q work && break
  sleep 0.05
done
# The stall age starts at the newer of the status mtime and the last successful ping, so age both.
backdate() {
  find "$TMP/work" -exec touch -t 202001010000 {} +
  for state in "$GROKBOT_STATE_DIR"/*.json; do
    case "$state" in *.observed.json) continue ;; esac
    jq '.clock = 1' "$state" > "$state.tmp"; mv "$state.tmp" "$state"
  done
}
slug() { printf '%s' "$(cd "$TMP/work" && pwd -P)" | sed 's/[^A-Za-z0-9]/-/g'; }
printf 'milestone building the thing' > "$TMP/work/.t3-status"
# Recent activity (just written files): no stall.
run sweep; total 0
# Quiet for longer than the threshold: one ping.
backdate
run sweep; total 1
[ "$(last .status)" = 'stalled 45m approval? milestone building the thing' ] || { echo "FAIL: stall status: $(last .status)"; exit 1; }
[ "$(last .harness)" = sweep ] || { echo 'FAIL: stall harness'; exit 1; }
# One ping per stall.
run sweep; total 1
# Activity ends the stall; a new stall with the same status file pings again.
touch "$TMP/work/newfile"
run sweep; total 1
rm "$TMP/work/newfile"; backdate
run sweep; total 2
# A recent session log counts as activity (long builds that write only the log).
mkdir -p "$HOME/.claude-test/projects/$(slug)"
touch "$HOME/.claude-test/projects/$(slug)/s.jsonl"
backdate
printf 'milestone another status' > "$TMP/work/.t3-status"; backdate
run sweep; total 2
rm -rf "$HOME/.claude-test"
run sweep; total 3
[ "$(last .status)" = 'stalled 45m approval? milestone another status' ] || { echo "FAIL: stall status 2: $(last .status)"; exit 1; }
# Finished statuses are not stalls, even with an idle harness open.
for st in 'done PR' 'idle' 'failed x' 'needs_input q'; do
  printf '%s' "$st" > "$TMP/work/.t3-status"; backdate
  run sweep
done
total 3
# No harness running in the worktree: the plain stalled ping from the stall watchdog, no "approval?".
kill "$fake_harness"; wait "$fake_harness" 2>/dev/null || true
printf 'milestone orphan' > "$TMP/work/.t3-status"; backdate
run sweep; total 4
last .status | grep -q '^stalled [0-9]*m milestone orphan$' || { echo "FAIL: plain stall: $(last .status)"; exit 1; }
unset GROKBOT_STALL_MINUTES

# ---- File names: .t3-callback/.t3-status; the removed .grokbot names are ignored -------------
rm -rf "$GROKBOT_STATE_DIR" "$GROKBOT_HOOKS_DIR/markers.tsv" "$GROKBOT_HOOKS_DIR"/threads.sqlite*
: > "$CALLS"
before_total=0
cp "$GROKBOT_HOOKS_DIR/test.env" "$GROKBOT_HOOKS_DIR/newbot.env"
cp "$GROKBOT_HOOKS_DIR/test.env" "$GROKBOT_HOOKS_DIR/oldbot.env"
N="$TMP/names"
mkdir -p "$N/sub" && git -C "$N" init -q
turn_end() { approve claude "$(jq -n --arg cwd "${1:-$N}" '{cwd:$cwd}')"; }
sent() { # <count> <bot> <status> <what>
  total "$1"
  [ "$(last .bot)" = "$2" ] && [ "$(last .status)" = "$3" ] || { echo "FAIL: $4: bot=$(last .bot) status=$(last .status)"; exit 1; }
}
# Old names only: .grokbot and .grokbot-status are no longer read, so the worktree is unmarked.
O="$TMP/oldnames"
mkdir -p "$O" && git -C "$O" init -q
printf 'oldbot\n' > "$O/.grokbot"
printf 'done old' > "$O/.grokbot-status"
turn_end "$O"; total 0
printf 'done old, new status' > "$O/.t3-status"
turn_end "$O"; total 0
grep -q "$O" "$GROKBOT_HOOKS_DIR/markers.tsv" 2>/dev/null && { echo 'FAIL: .grokbot worktree was mapped'; exit 1; }
# New names only. The hook creates neither file.
printf 'newbot\n' > "$N/.t3-callback"
turn_end; sent 1 newbot turn_ended_no_status 'new marker, no status file'
[ ! -e "$N/.t3-status" ] && [ ! -e "$N/.grokbot-status" ] && [ ! -e "$N/.grokbot" ] || { echo 'FAIL: hook wrote a file'; exit 1; }
printf 'done new' > "$N/.t3-status"
turn_end; sent 2 newbot 'done new' 'new names only'
# A .grokbot-status next to .t3-callback is ignored: no status file.
rm "$N/.t3-status"
printf 'done mixed 1' > "$N/.grokbot-status"
turn_end; sent 3 newbot turn_ended_no_status 'new marker, old status ignored'
rm "$N/.grokbot-status"
# The new files win over the Atoll names.
printf 'needs_input new' > "$N/.t3-status"
turn_end; sent 4 newbot 'needs_input new' 'new names'
printf '{"agent":"oldbot"}\n' > "$N/.atoll"
printf 'done atoll' > "$N/.atoll-status"
turn_end; sent 5 newbot 'needs_input new' 'new wins over .atoll'
rm "$N/.atoll" "$N/.atoll-status"
# Approval prompts find the new marker from a subdirectory and leave the status files alone.
codex_perm "$(jq -n --arg cwd "$N/sub" '{cwd:$cwd,tool_name:"Bash",tool_input:{command:"ls"}}')"   # local log only
approve claude-notify "$(jq -n --arg cwd "$N/sub" '{cwd:$cwd,notification_type:"permission_prompt",message:"Claude needs your permission to use Edit"}')"
sent 6 newbot 'needs_input approval Claude needs your permission to use Edit' 'approval, notification'
[ "$(cat "$N/.t3-status")" = 'needs_input new' ] && [ ! -e "$N/.grokbot-status" ] || { echo 'FAIL: approval touched a status file'; exit 1; }
# A removed new-name marker is reported through the marker map.
rm "$N/.t3-callback"
turn_end; total 7
[ "$(last .bot)" = newbot ] && [ "$(last .route)" = map ] || { echo "FAIL: new marker removed: $(tail -n1 "$CALLS")"; exit 1; }
last .status | grep -q '^worktree_missing ' || { echo "FAIL: new marker removed status: $(last .status)"; exit 1; }

# ---- needs_input atoll-ask callback skip ----------------------------------------------------
rm -rf "$GROKBOT_STATE_DIR" "$GROKBOT_HOOKS_DIR/markers.tsv" "$GROKBOT_HOOKS_DIR"/threads.sqlite*
: > "$CALLS"
before_total=0
export GROKBOT_T3_CLI=/nonexistent GROKBOT_T3_DB_LOOKUP=0 GROKBOT_STALL_MINUTES=45
A="$TMP/atoll-ask"
mkdir -p "$A" && git -C "$A" init -q
A="$(cd "$A" && pwd -P)"
A_KEY="$(printf '%s' "$A" | shasum -a 256 | awk '{print $1}')"
printf 'test\n' > "$A/.t3-callback"
ask_stop() {
  printf '%s' "$1" > "$A/.t3-status"
  approve claude "$(jq -n --arg cwd "$A" '{cwd:$cwd}')"
}
ask_row() {
  sqlite3 -batch "$GROKBOT_HOOKS_DIR/threads.sqlite" "SELECT $1 FROM threads WHERE worktree='$A';"
}

# Stop hook skips needs_input atoll-ask <url>, logs skip, updates registry, leaves .t3-status alone.
skip_before=$(grep -c "claude bot=test skipped atoll-ask $A$" "$GROKBOT_HOOKS_DIR/notify.log" || true)
ask_stop 'needs_input atoll-ask https://atollhq.com/asks/123'
total 0
[ "$(grep -c "claude bot=test skipped atoll-ask $A$" "$GROKBOT_HOOKS_DIR/notify.log" || true)" = "$((skip_before + 1))" ] || { echo 'FAIL: skipped atoll-ask not logged'; exit 1; }
[ "$(ask_row status_word)" = needs_input ] && [ "$(ask_row state)" = open ] || { echo "FAIL: atoll-ask registry: $(ask_row 'status_word,state')"; exit 1; }
[ "$(ask_row status_note)" = 'atoll-ask https://atollhq.com/asks/123' ] || { echo "FAIL: atoll-ask note: $(ask_row status_note)"; exit 1; }
[ -z "$(ask_row started_at)" ] || { echo "FAIL: atoll-ask started_at not cleared: $(ask_row started_at)"; exit 1; }
[ "$(cat "$A/.t3-status")" = 'needs_input atoll-ask https://atollhq.com/asks/123' ] || { echo 'FAIL: .t3-status modified'; exit 1; }

# Edge cases that still skip on Stop.
ask_stop 'needs_input atoll-ask https://atollhq.com/asks/notify'
ask_stop 'needs_input atoll-ask https://atollhq.com/asks/123 notify-later'
ask_stop $'needs_input atoll-ask https://atollhq.com/asks/123\nplease notify'
ask_stop 'needs_input atoll-ask'
total 0

# Sweep skips aged atoll-ask (both without and with a running quiet harness).
ask_stop 'needs_input atoll-ask https://atollhq.com/asks/123'
find "$A" -exec touch -t 202001010000 {} +
jq '.clock = 1' "$GROKBOT_STATE_DIR/$A_KEY.json" > "$GROKBOT_STATE_DIR/$A_KEY.json.tmp"
mv "$GROKBOT_STATE_DIR/$A_KEY.json.tmp" "$GROKBOT_STATE_DIR/$A_KEY.json"
GROKBOT_STALE_SECONDS=2 run sweep
total 0
grep -q "sweep bot=test skipped atoll-ask $A$" "$GROKBOT_HOOKS_DIR/notify.log" || { echo 'FAIL: sweep skip not logged'; exit 1; }
[ "$(jq -r '.clock' "$GROKBOT_STATE_DIR/$A_KEY.json")" = 1 ] || { echo 'FAIL: sweep churned cache clock'; exit 1; }

( cd "$A" && exec "$TMP/bin/claude" 300 </dev/null >/dev/null 2>&1 ) &
fake_ask_harness=$!
trap 'kill "$fake_harness" "$fake_ask_harness" 2>/dev/null || true; rm -rf "$TMP"' EXIT
LSOF="$(command -v lsof 2>/dev/null || echo /usr/sbin/lsof)"
for ((i=0; i<100; i++)); do
  "$LSOF" -a -d cwd -Fn -p "$fake_ask_harness" 2>/dev/null | grep -q "$A" && break
  sleep 0.05
done
GROKBOT_STALE_SECONDS=2 run sweep
total 0
kill "$fake_ask_harness"; wait "$fake_ask_harness" 2>/dev/null || true

# Escape hatch: exact word `notify` from field 4 onward sends (and repeats like any needs_input).
ask_stop 'needs_input atoll-ask https://atollhq.com/asks/123 notify'
sent 1 test 'needs_input atoll-ask https://atollhq.com/asks/123 notify' 'atoll-ask notify escape hatch'
ask_stop 'needs_input atoll-ask https://atollhq.com/asks/123 notify'
sent 2 test 'needs_input atoll-ask https://atollhq.com/asks/123 notify' 'atoll-ask notify repeats'
ask_stop 'needs_input atoll-ask https://atollhq.com/asks/123 urgent notify'
sent 3 test 'needs_input atoll-ask https://atollhq.com/asks/123 urgent notify' 'atoll-ask urgent notify'

# Non-skip cases: each must send.
ask_stop 'needs_input question'
sent 4 test 'needs_input question' 'plain needs_input'
ask_stop 'needs_input approval Bash: ls'
sent 5 test 'needs_input approval Bash: ls' 'needs_input approval in status file'
printf 'needs_input atoll-ask https://atollhq.com/asks/123' > "$A/.t3-status"
approve claude-notify "$(jq -n --arg cwd "$A" '{cwd:$cwd,notification_type:"permission_prompt",message:"Claude needs your permission to use Bash"}')"
sent 6 test 'needs_input approval Claude needs your permission to use Bash' 'claude-notify during atoll-ask'
[ "$(cat "$A/.t3-status")" = 'needs_input atoll-ask https://atollhq.com/asks/123' ] || { echo 'FAIL: claude-notify touched .t3-status'; exit 1; }
ask_stop 'needs_input atoll-asking https://atollhq.com/asks/123'
sent 7 test 'needs_input atoll-asking https://atollhq.com/asks/123' 'prefix atoll-asking'
ask_stop $'needs_input\natoll-ask https://atollhq.com/asks/123'
sent 8 test $'needs_input\natoll-ask https://atollhq.com/asks/123' 'atoll-ask on line 2'
ask_stop 'failed build broken'
sent 9 test 'failed build broken' 'failed'
ask_stop 'done finished'
sent 10 test 'done finished' 'done'
ask_stop 'milestone step 1'
sent 11 test 'milestone step 1' 'milestone'
ask_stop 'idle'
sent 12 test 'idle' 'idle'

# Plain stall still fires for non-atoll-ask status.
printf 'milestone still working' > "$A/.t3-status"
find "$A" -exec touch -t 202001010000 {} +
jq '.clock = 1' "$GROKBOT_STATE_DIR/$A_KEY.json" > "$GROKBOT_STATE_DIR/$A_KEY.json.tmp"
mv "$GROKBOT_STATE_DIR/$A_KEY.json.tmp" "$GROKBOT_STATE_DIR/$A_KEY.json"
run sweep
total 13
last .status | grep -q '^stalled [0-9]*m milestone still working$' || { echo "FAIL: plain stall: $(last .status)"; exit 1; }

# turn_died still fires if a follow-up turn dies while .t3-status is still needs_input atoll-ask <url>.
ask_stop 'needs_input atoll-ask https://atollhq.com/asks/123'
total 13
approve claude-start "$(jq -n --arg cwd "$A" '{cwd:$cwd,session_id:"s-ask"}')"
printf '%s\n' "$(( ($(date +%s) - 100 * 60) * 1000000 ))" > "$GROKBOT_STATE_DIR/$A_KEY.turn_ended"
printf '%s\n' "$(( ($(date +%s) - 50 * 60) * 1000000 ))" > "$GROKBOT_STATE_DIR/$A_KEY.turn_started"
find "$A" -exec touch -t 202001010000 {} +
run sweep
total 14
[ "$(last .status)" = 'stalled 50m turn_died needs_input atoll-ask https://atollhq.com/asks/123' ] || { echo "FAIL: turn_died during atoll-ask: $(last .status)"; exit 1; }

# Dedupe and registry recovery after answer (exact same status as before the ask still sends).
ask_stop 'done PR'
sent 15 test 'done PR' 'done before ask'
[ "$(ask_row status_word)" = done ] && [ "$(ask_row state)" = done ] || { echo 'FAIL: done registry before ask'; exit 1; }
ask_stop 'needs_input atoll-ask https://atollhq.com/asks/123'
total 15
[ "$(ask_row status_word)" = needs_input ] && [ "$(ask_row state)" = open ] || { echo 'FAIL: ask registry state'; exit 1; }
ask_stop 'done PR'
sent 16 test 'done PR' 'same done PR after skipped ask'
[ "$(ask_row status_word)" = done ] && [ "$(ask_row state)" = done ] || { echo 'FAIL: done registry after ask'; exit 1; }
ask_stop 'needs_input atoll-ask https://atollhq.com/asks/456'
total 16
ask_stop 'done PR #2'
sent 17 test 'done PR #2' 'done PR #2 after skipped ask'

printf 'PASS: needs_input atoll-ask skip (Stop, sweep, edge cases, notify escape hatch, non-skip, turn_died, dedupe recovery)\n'
printf 'PASS: .t3-callback/.t3-status (new names, .grokbot names ignored, .atoll order, approval, removed marker)\n'
printf 'PASS: approval pings (Claude Notification sent, Codex PermissionRequest local log only, filtering, no dedupe), stall sweep, inherited lock on worker death, concurrency, abandoned lock, waiting, idle, dedupe, urgent repeats, unknown, milestone, byte identity, stale sweep/reset, missing marker\n'
