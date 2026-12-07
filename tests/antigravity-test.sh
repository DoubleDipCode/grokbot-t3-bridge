#!/bin/bash
# shellcheck disable=SC2015,SC2016 # the A && B || fail lines are checks, not if/else
# Antigravity (agy) hooks: PreInvocation (antigravity-start) and Stop (antigravity). Isolated: temp HOME,
# hooks and state dirs, stub curl/pgrep/lsof. Touches no live config.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
unset T3CODE_THREAD_ID T3CODE_CLI_PATH GROKBOT_STALL_MINUTES GROKBOT_REGISTRY CLAUDE_CONFIG_DIR GROKBOT_RUN_FAILURES
export HOME="$TMP/home" T3CODE_HOME="$TMP/t3"
export GROKBOT_T3_CLI=/nonexistent GROKBOT_T3_DB_LOOKUP=0   # never reach the real T3
export GROKBOT_HOOKS_DIR="$TMP/hooks" GROKBOT_STATE_DIR="$TMP/state"
export CALLS="$TMP/calls" PGREP_ARGS="$TMP/pgrep-args" CURL_FAIL="$TMP/curl-fail"
mkdir -p "$TMP/bin" "$HOME" "$GROKBOT_HOOKS_DIR"
cp "$REPO/hooks/registry-lib.sh" "$GROKBOT_HOOKS_DIR/"
printf 'GROKBOT_WEBHOOK_URL=http://test.invalid\n' > "$GROKBOT_HOOKS_DIR/one.env"
cat > "$TMP/bin/curl" <<'STUB'
#!/bin/bash
while [ "$#" -gt 0 ]; do
  if [ "$1" = --data ]; then
    [ ! -f "$CURL_FAIL" ] || { printf 500; exit 0; }
    printf '%s\n' "$2" | jq -c . >> "$CALLS"; break
  fi
  shift
done
printf 200
STUB
cat > "$TMP/bin/pgrep" <<'STUB'
#!/bin/bash
printf '%s\n' "$*" >> "$PGREP_ARGS"
exit 1
STUB
chmod +x "$TMP/bin/"*
export PATH="$TMP/bin:$PATH"

cd "$TMP"   # hooks without a cwd fall back to $PWD: keep that away from the repository
LOGF="$GROKBOT_HOOKS_DIR/notify.log"
fail() { echo "FAIL: $*" >&2; tail -n 6 "$LOGF" >&2 2>/dev/null; exit 1; }
touch "$CALLS" "$LOGF"

WORK="$TMP/work"; mkdir -p "$WORK"; git -C "$WORK" init -q -b main; WORK="$(cd "$WORK" && pwd -P)"
printf 'one\n' > "$WORK/.t3-callback"
printf 'done PR #1\n' > "$WORK/.t3-status"
KEY="$(printf '%s' "$WORK" | shasum -a 256 | awk '{print $1}')"
TRANSCRIPT="$TMP/transcript_full.jsonl"
# User input, an early answer, tool noise, the final answer (two lines), then an empty answer and noise.
{
  jq -nc '{step_index:0,source:"USER",type:"USER_INPUT",status:"DONE",content:"do it"}'
  jq -nc '{step_index:1,source:"MODEL",type:"PLANNER_RESPONSE",status:"DONE",content:"first thoughts"}'
  jq -nc '{step_index:2,source:"MODEL",type:"GENERIC",status:"DONE",content:"tool output"}'
  jq -nc '{step_index:3,source:"MODEL",type:"PLANNER_RESPONSE",status:"DONE",content:"final answer\nsecond line"}'
  jq -nc '{step_index:4,source:"MODEL",type:"PLANNER_RESPONSE",status:"DONE",content:""}'
  jq -nc '{step_index:5,source:"MODEL",type:"GENERIC",status:"DONE",content:"later noise"}'
  echo 'not json at all'
} > "$TRANSCRIPT"

# agy <mode> <json> [wait|nowait]: runs a hook the way agy does. Prints nothing itself; sets OUT (stdout of
# the hook). Waits for the backgrounded worker unless told not to.
agy() {
  local before i
  touch "$LOGF"
  before=$(grep -c worker-complete "$LOGF" || true)
  OUT="$(printf '%s' "$2" | bash "$REPO/hooks/notify.sh" "$1")"
  [ "$OUT" = '{}' ] || fail "$1 printed '$OUT' instead of {}"
  [ "${3:-wait}" = wait ] || return 0
  for ((i=0; i<300; i++)); do
    [ "$(grep -c worker-complete "$LOGF" || true)" -gt "$before" ] && return
    sleep 0.02
  done
  fail "$1 worker did not finish"
}
stop_json() { # [terminationReason] [error] [cwd]
  jq -nc --arg cwd "${3:-$WORK}" --arg tr "$TRANSCRIPT" --arg reason "${1:-NO_TOOL_CALL}" --arg err "${2:-}" \
    '{conversationId:"conv-1",cwd:$cwd,workspacePaths:[$cwd],transcriptPath:$tr,hookEventName:"Stop",executionNum:0,
      terminationReason:$reason,error:$err,fullyIdle:true,continuationActive:false,lastUserInput:"do it",modelName:"m"}'
}
pre_json() { # [invocationNum or "none"]
  jq -nc --arg cwd "$WORK" --arg tr "$TRANSCRIPT" --arg n "${1:-0}" \
    '{conversationId:"conv-1",cwd:$cwd,workspacePaths:[$cwd],transcriptPath:$tr,hookEventName:"PreInvocation",
      initialNumSteps:1,lastUserInput:"do it",modelName:"m"} + (if $n == "none" then {} else {invocationNum:($n|tonumber)} end)'
}
count() { [ "$(wc -l < "$CALLS" | tr -d ' ')" = "$1" ] || fail "expected $1 sends, got $(wc -l < "$CALLS" | tr -d ' '): $(cat "$CALLS")"; }
last() { tail -n 1 "$CALLS" | jq -r "$1"; }

# --- 1. Stop: the payload. ---
agy antigravity "$(stop_json)"
count 1
[ "$(last .bot)" = one ] && [ "$(last .harness)" = antigravity ] || fail "bot/harness: $(tail -n1 "$CALLS")"
[ "$(last .session_id)" = conv-1 ] && [ "$(last .transcript_path)" = "$TRANSCRIPT" ] || fail "session/transcript: $(tail -n1 "$CALLS")"
[ "$(last .last_message)" = $'final answer\nsecond line' ] || fail "last_message: $(last .last_message)"
[ "$(last .worktree)" = "$WORK" ] && [ "$(last .cwd)" = "$WORK" ] && [ "$(last .status)" = 'done PR #1' ] || fail "worktree/cwd/status: $(tail -n1 "$CALLS")"
[ -f "$GROKBOT_STATE_DIR/$KEY.turn_ended" ] || fail 'Stop did not write turn_ended'

# --- 2. Stop: a turn that did not end normally says why; a normal reason adds nothing. ---
printf 'done PR #2\n' > "$WORK/.t3-status"
agy antigravity "$(stop_json ERROR $'model said\nno')"
[ "$(last .last_message)" = $'final answer\nsecond line\n[antigravity stop: ERROR: model said no]' ] || fail "ERROR note: $(last .last_message)"
printf 'done PR #3\n' > "$WORK/.t3-status"
agy antigravity "$(stop_json USER_CANCELED)"
[ "$(last .last_message)" = $'final answer\nsecond line\n[antigravity stop: USER_CANCELED]' ] || fail "USER_CANCELED note: $(last .last_message)"
printf 'done PR #4\n' > "$WORK/.t3-status"
agy antigravity "$(stop_json TERMINAL_STEP_TYPE)"
[ "$(last .last_message)" = $'final answer\nsecond line' ] || fail "TERMINAL_STEP_TYPE note: $(last .last_message)"
# The note survives the 1500 byte cap, and so does a long error cut to 200 bytes.
{ jq -nc --arg c "$(head -c 3000 /dev/zero | tr '\0' x)" '{step_index:9,source:"MODEL",type:"PLANNER_RESPONSE",content:$c}'; } >> "$TRANSCRIPT"
printf 'done PR #5\n' > "$WORK/.t3-status"
agy antigravity "$(stop_json MAX_INVOCATIONS "$(head -c 500 /dev/zero | tr '\0' e)")"
msg="$(last .last_message)"
[ "$(printf '%s' "$msg" | wc -c | tr -d ' ')" -le 1500 ] || fail "message over the cap: $(printf '%s' "$msg" | wc -c)"
case "$msg" in *"[antigravity stop: MAX_INVOCATIONS: eee"*"e]") ;; *) fail "note missing from capped message: ${msg: -80}" ;; esac
# No transcript: the message is empty, the ping still goes out.
printf 'done PR #6\n' > "$WORK/.t3-status"
jq -nc --arg cwd "$WORK" '{conversationId:"conv-2",cwd:$cwd,hookEventName:"Stop",terminationReason:"NO_TOOL_CALL"}' > "$TMP/in.json"
agy antigravity "$(cat "$TMP/in.json")"
[ "$(last .last_message)" = '' ] && [ "$(last .session_id)" = conv-2 ] || fail "no transcript: $(tail -n1 "$CALLS")"
# No cwd: the first workspace path.
printf 'done PR #7\n' > "$WORK/.t3-status"
jq -nc --arg cwd "$WORK" '{conversationId:"conv-3",workspacePaths:[$cwd],hookEventName:"Stop",terminationReason:"NO_TOOL_CALL"}' > "$TMP/in.json"
agy antigravity "$(cat "$TMP/in.json")"
[ "$(last .worktree)" = "$WORK" ] || fail "workspacePaths fallback: $(tail -n1 "$CALLS")"

# --- 3. stdout is exactly {} whatever happens. ---
: > "$CALLS"
NM="$TMP/nomarker"; mkdir -p "$NM"; git -C "$NM" init -q -b main; NM="$(cd "$NM" && pwd -P)"
agy antigravity "$(stop_json NO_TOOL_CALL '' "$NM")"
agy antigravity-start "$(pre_json 0 | jq -c --arg c "$NM" '.cwd=$c')" nowait   # no marker, not T3: no worker
grep -q "antigravity no-marker $NM" "$LOGF" || fail 'no-marker not logged'
count 0
agy antigravity 'not json'
agy antigravity-start '' nowait
agy antigravity-start '{}' nowait
OUT="$(printf '%s' "$(stop_json)" | GROKBOT_HOOKS_DIR="$TMP/not-installed" bash "$REPO/hooks/notify.sh" antigravity)"
[ "$OUT" = '{}' ] || fail "not installed printed '$OUT'"
OUT="$(printf '%s' "$(pre_json 1)" | GROKBOT_HOOKS_DIR="$TMP/not-installed" bash "$REPO/hooks/notify.sh" antigravity-start)"
[ "$OUT" = '{}' ] || fail "not installed (start) printed '$OUT'"
# Nothing else on stdout or stderr-to-stdout, byte for byte.
[ "$(printf '%s' "$(stop_json)" | bash "$REPO/hooks/notify.sh" antigravity 2>&1 | od -An -c | tr -d ' \n')" = '{}\n' ] || fail 'output is not exactly {} plus a newline'
sleep 0.5
# The other harness modes still print nothing.
: > "$CALLS"
OUT="$(jq -nc --arg cwd "$WORK" '{cwd:$cwd,session_id:"s"}' | bash "$REPO/hooks/notify.sh" claude-start)"
[ -z "$OUT" ] || fail "claude-start printed: $OUT"
OUT="$(jq -nc --arg cwd "$WORK" '{cwd:$cwd,session_id:"s"}' | bash "$REPO/hooks/notify.sh" claude)"
[ -z "$OUT" ] || fail "claude printed: $OUT"
sleep 0.5

# --- 4. PreInvocation: only the first model call of a turn counts. ---
rm -rf "$GROKBOT_STATE_DIR" "$GROKBOT_HOOKS_DIR"/markers.tsv "$GROKBOT_HOOKS_DIR"/threads.sqlite*
: > "$CALLS"
before=$(grep -c worker-complete "$LOGF" || true)
agy antigravity-start "$(pre_json 1)" nowait
agy antigravity-start "$(pre_json 7)" nowait
sleep 0.3
[ ! -e "$GROKBOT_STATE_DIR" ] || fail "invocationNum > 0 touched the state dir: $(ls "$GROKBOT_STATE_DIR")"
[ "$(grep -c worker-complete "$LOGF" || true)" = "$before" ] || fail 'invocationNum > 0 started a worker'
[ ! -e "$GROKBOT_HOOKS_DIR/markers.tsv" ] || fail 'invocationNum > 0 wrote markers.tsv'
agy antigravity-start "$(pre_json 0)"
[ -f "$GROKBOT_STATE_DIR/$KEY.turn_started" ] || fail 'invocationNum 0 did not write turn_started'
[ "$(cat "$GROKBOT_STATE_DIR/$KEY.transcript")" = "$TRANSCRIPT" ] || fail 'transcript path not saved at turn start'
grep -q "^$WORK	one$" "$GROKBOT_HOOKS_DIR/markers.tsv" || fail 'turn start did not record the worktree'
row() { sqlite3 -batch "$GROKBOT_HOOKS_DIR/threads.sqlite" "SELECT $1 FROM threads WHERE worktree='$WORK';"; }
[ "$(row status_word)" = running ] && [ "$(row harness)" = antigravity ] && [ "$(row session_id)" = conv-1 ] || fail "registry row: $(row status_word) $(row harness) $(row session_id)"
count 0
# Only a numeric 0 is a start: a missing invocationNum must not move the turn start.
rm -f "$GROKBOT_STATE_DIR/$KEY.turn_started"
agy antigravity-start "$(pre_json none)" nowait
[ ! -e "$GROKBOT_STATE_DIR/$KEY.turn_started" ] || fail 'no invocationNum: treated as a start'
agy antigravity-start "$(pre_json 0)"
# The Stop after it ends the turn.
s="$(cat "$GROKBOT_STATE_DIR/$KEY.turn_started")"
printf 'done PR #8\n' > "$WORK/.t3-status"
agy antigravity "$(stop_json)"
e="$(cat "$GROKBOT_STATE_DIR/$KEY.turn_ended")"
[ "$e" -ge "$s" ] || fail "turn_ended $e before turn_started $s"
count 1
[ "$(row status_word)" = done ] || fail "registry after Stop: $(row status_word)"
# The delivery record for the failed-run sweep: the exact turn end, written only after a successful post.
[ "$(cut -d" " -f1 "$GROKBOT_STATE_DIR/$KEY.end_sent")" = "$e" ] || fail 'end_sent is not the delivered turn end'
# A failed post and a waiting status (no post) leave it alone.
touch "$CURL_FAIL"; printf 'failed boom\n' > "$WORK/.t3-status"
agy antigravity "$(stop_json)"
rm -f "$CURL_FAIL"
[ "$(cut -d" " -f1 "$GROKBOT_STATE_DIR/$KEY.end_sent")" = "$e" ] || fail 'end_sent moved after a failed post'
# With a known thread id the record is also kept per thread (for shared root checkouts).
printf 'done PR #9\n' > "$WORK/.t3-status"
T3CODE_THREAD_ID=thr-1 agy antigravity "$(stop_json)"
TK="$(printf '%s' thr-1 | shasum -a 256 | awk '{print $1}')"
[ "$(cut -d' ' -f2 "$GROKBOT_STATE_DIR/threads/$TK.end_sent" 2>/dev/null)" = thr-1 ] || fail 'per-thread end_sent missing'
e="$(cut -d' ' -f1 "$GROKBOT_STATE_DIR/$KEY.end_sent")"
count 2
printf 'waiting for CI\n' > "$WORK/.t3-status"
agy antigravity "$(stop_json)"
[ "$(cut -d" " -f1 "$GROKBOT_STATE_DIR/$KEY.end_sent")" = "$e" ] || fail 'end_sent moved for a waiting status (nothing sent)'
count 2
printf 'done PR #8\n' > "$WORK/.t3-status"

# --- 5. The sweep looks for agy when it decides whether a harness is still alive. ---
agy antigravity-start "$(pre_json 0)"
printf '%s\n' "$(( ($(date +%s) - 50 * 60) * 1000000 ))" > "$GROKBOT_STATE_DIR/$KEY.turn_started"
printf '%s\n' "$(( ($(date +%s) - 100 * 60) * 1000000 ))" > "$GROKBOT_STATE_DIR/$KEY.turn_ended"
perl -e 'utime time - 7200, time - 7200, @ARGV' "$WORK/.t3-status" "$WORK/.t3-callback"   # quiet for a long while
: > "$PGREP_ARGS"
bash "$REPO/hooks/notify.sh" --sweep
grep -q 'agy' "$PGREP_ARGS" || fail "pgrep pattern lacks agy: $(cat "$PGREP_ARGS")"
[ "$(last .status)" = 'stalled 50m turn_died done PR #8' ] || fail "turn_died after an Antigravity start: $(tail -n1 "$CALLS")"
[ "$(cut -d" " -f1 "$GROKBOT_STATE_DIR/$KEY.dead_sent")" = "$(cat "$GROKBOT_STATE_DIR/$KEY.turn_started")" ] || fail 'dead_sent not written after a delivered turn_died'

echo "PASS: Antigravity hooks (Stop payload, termination note, {} on every exit, PreInvocation first call only, turn_started/turn_ended, agy in the harness check)"
