#!/bin/bash
# shellcheck disable=SC2015,SC2016 # the A && B || fail lines are checks, not if/else; single quotes keep $ literal
# The sweep over T3 runs that failed without any hook firing (sweep_runs): baseline, routing, once per
# run, dedupe against the Stop hook, retries, switches. Uses a fake T3 database in a temporary directory
# and a stub curl. Never touches the real T3, ~/.grokbot-hooks or any harness config.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
unset T3CODE_THREAD_ID T3CODE_CLI_PATH T3CODE_HOME GROKBOT_REGISTRY GROKBOT_RUN_FAILURES GROKBOT_APPROVAL_MINUTES GROKBOT_T3_DB_LOOKUP
export HOME="$TMP/home" GROKBOT_HOOKS_DIR="$TMP/hooks" GROKBOT_STATE_DIR="$TMP/state" CALLS="$TMP/calls" FAKE="$TMP/fake"
export GROKBOT_T3_CLI=/nonexistent GROKBOT_T3_DB="$TMP/t3.sqlite"
mkdir -p "$HOME" "$GROKBOT_HOOKS_DIR" "$TMP/bin" "$FAKE"
cp "$REPO/hooks/registry-lib.sh" "$GROKBOT_HOOKS_DIR/"
LOGF="$GROKBOT_HOOKS_DIR/notify.log"
touch "$LOGF" "$CALLS"
fail() { echo "FAIL: $*" >&2; tail -n 8 "$LOGF" >&2; exit 1; }

cat > "$TMP/bin/curl" <<'STUB'
#!/bin/bash
while [ "$#" -gt 0 ]; do
  if [ "$1" = --data ]; then
    [ ! -f "$FAKE/CURL_FAIL" ] || { printf 500; exit 0; }
    printf '%s\n' "$2" | jq -c . >> "$CALLS"; break
  fi
  shift
done
printf 200
STUB
cat > "$TMP/bin/pgrep" <<'STUB'
#!/bin/bash
exit 1
STUB
chmod +x "$TMP/bin/curl" "$TMP/bin/pgrep"
export PATH="$TMP/bin:$PATH"
for b in grokky other; do printf 'GROKBOT_WEBHOOK_URL=http://test.invalid\n' > "$GROKBOT_HOOKS_DIR/$b.env"; done

sqlite3 "$GROKBOT_T3_DB" "
CREATE TABLE orchestration_v2_projection_threads(thread_id TEXT PRIMARY KEY, project_id TEXT, title TEXT, updated_at TEXT, archived_at TEXT, deleted_at TEXT, payload_json TEXT);
CREATE TABLE orchestration_v2_projection_runs(run_id TEXT PRIMARY KEY, thread_id TEXT, ordinal INT, provider TEXT, provider_thread_id TEXT, status TEXT, requested_at TEXT, completed_at TEXT, payload_json TEXT, provider_instance_id TEXT);
CREATE TABLE orchestration_v2_projection_turn_items(turn_item_id TEXT PRIMARY KEY, thread_id TEXT, run_id TEXT, node_id TEXT, provider_thread_id TEXT, provider_turn_id TEXT, parent_item_id TEXT, ordinal INT, type TEXT, status TEXT, updated_at TEXT, payload_json TEXT, inline_work_output INT);
CREATE TABLE orchestration_v2_projection_runtime_requests(runtime_request_id TEXT PRIMARY KEY, thread_id TEXT, kind TEXT, status TEXT, created_at TEXT, resolved_at TEXT);
CREATE TABLE projection_projects(project_id TEXT PRIMARY KEY, title TEXT, workspace_root TEXT, deleted_at TEXT);"

sq() { printf "'%s'" "${1//\'/\'\'}"; }
# db_thread <id> <worktree> [archived] [deleted]
db_thread() {
  sqlite3 "$GROKBOT_T3_DB" "INSERT INTO orchestration_v2_projection_threads VALUES($(sq "$1"),'proj-1',$(sq "Thread $1"),'2026-12-07T10:00:00Z',
    $([ -n "${3:-}" ] && echo "'2026-12-07T00:00:00Z'" || echo NULL),$([ -n "${4:-}" ] && echo "'2026-12-07T00:00:00Z'" || echo NULL),
    json_object('worktreePath',$(sq "$2")));"
}
# db_run <id> <thread> <status> <started minutes ago or -> <completed minutes ago> [provider instance]
db_run() {
  local started='null' pi="${6:-antigravity}"
  [ "$4" = - ] || started="strftime('%Y-%m-%dT%H:%M:%fZ','now','-$4 minutes')"
  sqlite3 "$GROKBOT_T3_DB" "INSERT INTO orchestration_v2_projection_runs VALUES($(sq "$1"),$(sq "$2"),1,'antigravity',NULL,$(sq "$3"),
    strftime('%Y-%m-%dT%H:%M:%fZ','now','-$(( $5 + 1 )) minutes'),strftime('%Y-%m-%dT%H:%M:%fZ','now','-$5 minutes'),
    json_object('startedAt',$started,'providerInstanceId',$(sq "$pi")),$(sq "$pi"));"
}
# db_error <run> <item id suffix> <message>: an error item of a run (the open-failure signal when the suffix says so)
db_error() {
  sqlite3 "$GROKBOT_T3_DB" "INSERT INTO orchestration_v2_projection_turn_items VALUES($(sq "$1:$2"),'x',$(sq "$1"),NULL,NULL,NULL,NULL,1,'error','completed','2026-12-07T10:00:00Z',
    json_object('title','Provider session failed to open','failure',json_object('class','provider_error','message',$(sq "$3"),'code',NULL)),0);"
}
# db_brief <thread> <text>: the thread's first user message
db_brief() {
  sqlite3 "$GROKBOT_T3_DB" "INSERT INTO orchestration_v2_projection_turn_items VALUES($(sq "brief-$1"),$(sq "$1"),NULL,NULL,NULL,NULL,NULL,1,'user_message','completed','2026-12-07T09:00:00Z',
    json_object('text',$(sq "$2")),0);"
}
mkwt() { mkdir -p "$TMP/$1"; git -C "$TMP/$1" init -q -b "br-$1"; (cd "$TMP/$1" && pwd -P); }
sweep() { bash "$REPO/hooks/notify.sh" --sweep; }
count() { [ "$(wc -l < "$CALLS" | tr -d ' ')" = "$1" ] || fail "expected $1 sends, got $(wc -l < "$CALLS" | tr -d ' '): $(cat "$CALLS")"; }
last() { tail -n 1 "$CALLS" | jq -r "$1"; }
rstate() { cat "$GROKBOT_STATE_DIR/runs/$(printf '%s' "$1" | shasum -a 256 | awk '{print $1}')" 2>/dev/null || echo none; }
wkey() { printf '%s' "$1" | shasum -a 256 | awk '{print $1}'; }

BRIEF="You are on the review task. First step: \`printf 'grokky\\n' > .t3-callback && printf '%s\\n' .t3-callback .t3-status >> \"\$(git rev-parse --git-common-dir)/info/exclude\"\`"
SIGNAL='signal:provider-session-open-failure'
MSG='Failed to open antigravity provider session provider-session:abc: not signed in'

W1="$(mkwt w1)"; W2="$(mkwt w2)"; W3="$(mkwt w3)"; W4="$(mkwt w4)"; W5="$(mkwt w5)"; W6="$(mkwt w6)"; W7="$(mkwt w7)"
printf 'other\n' > "$W2/.t3-callback"; printf 'grokky\n' > "$W3/.t3-callback"; printf 'grokky\n' > "$W4/.t3-callback"

# --- 0. T3's database cannot be read: no baseline is made, so the first real sweep still has one. ---
GROKBOT_T3_DB="$TMP/missing.sqlite" sweep
[ ! -e "$GROKBOT_STATE_DIR/runs" ] || fail 'baseline made without a readable database'

# --- 1. Baseline: what already failed is recorded, never sent. ---
db_thread tA "$TMP/gone-a"; db_brief tA "$BRIEF"
db_run run-old tA failed - 60                              # failed an hour ago
db_run run-ancient tA failed - 3000                        # more than 48 hours: not even listed
db_run run-fine tA completed 10 5
sweep
count 0
grep -q 'sweep runs baseline n=1$' "$LOGF" || fail "baseline not logged: $(grep baseline "$LOGF")"
[ "$(rstate run-old)" = baseline ] && [ "$(rstate run-ancient)" = none ] || fail 'baseline state'
sweep; count 0

# --- 2. A session that never opened, in a worktree with no marker yet: the brief names the bot. ---
db_thread t1 "$W1"; db_brief t1 "$BRIEF"
db_run run-1 t1 failed - 2
db_error run-1 "$SIGNAL" "$MSG"
sweep
count 1
[ "$(last .bot)" = grokky ] && [ "$(last .harness)" = t3-run ] && [ "$(last .route)" = brief ] || fail "payload: $(tail -n1 "$CALLS")"
[ "$(last .status)" = "failed open_failed antigravity: $MSG" ] || fail "status: $(last .status)"
[ "$(last .thread_id)" = t1 ] && [ "$(last .thread_title)" = 'Thread t1' ] && [ "$(last .thread_source)" = t3db ] && [ "$(last .project_id)" = proj-1 ] || fail "thread fields: $(tail -n1 "$CALLS")"
[ "$(last .worktree)" = "$W1" ] && [ "$(last .branch)" = br-w1 ] && [ "$(last .last_message)" = '' ] || fail "worktree fields: $(tail -n1 "$CALLS")"
[ "$(rstate run-1)" = sent ] || fail "state: $(rstate run-1)"
# No status file, no dedupe cache, no stall marker: this is not a turn end.
[ ! -e "$W1/.t3-status" ] && [ ! -e "$W1/.grokbot-status" ] || fail 'status file written'
[ -z "$(find "$GROKBOT_STATE_DIR" -maxdepth 1 \( -name "$(wkey "$W1")*" -o -name '*.stalled' \) -print)" ] || fail "state written for the worktree: $(ls "$GROKBOT_STATE_DIR")"
sweep; sweep
count 1                                                    # once per run

# --- 3. A marked worktree routes by its marker. ---
db_thread t2 "$W2"; db_brief t2 "$BRIEF"
db_run run-2 t2 failed - 2
db_error run-2 "$SIGNAL" "$MSG"
sweep
count 2
[ "$(last .bot)" = other ] && [ "$(last .route)" = marker ] && [ "$(last .thread_id)" = t2 ] || fail "marker route: $(tail -n1 "$CALLS")"

# --- 4. A run that started: covered when a delivered Stop already reported the turn, else run_failed. ---
mkdir -p "$GROKBOT_STATE_DIR"
db_thread t3 "$W3"
db_run run-3 t3 failed 30 5                                # started 30 minutes ago
db_error run-3 'error:1' 'Model quota exceeded'
printf '%s\n' "$(( ($(date +%s) - 10 * 60) * 1000000 ))" > "$GROKBOT_STATE_DIR/$(wkey "$W3").end_sent"   # a Stop at minute -10, delivered
db_thread t4 "$W4"
db_run run-4 t4 failed 30 5
db_error run-4 'error:1' 'Model quota exceeded'
printf '%s\n' "$(( ($(date +%s) - 40 * 60) * 1000000 ))" > "$GROKBOT_STATE_DIR/$(wkey "$W4").turn_ended"   # an older turn's Stop
sweep
count 3
[ "$(rstate run-3)" = covered ] || fail "covered state: $(rstate run-3)"
[ "$(last .thread_id)" = t4 ] && [ "$(last .status)" = 'failed run_failed antigravity: Model quota exceeded' ] || fail "run_failed: $(tail -n1 "$CALLS")"
[ "$(last .bot)" = grokky ] && [ "$(last .route)" = marker ] || fail "run_failed route: $(tail -n1 "$CALLS")"
sweep; count 3

# --- 5. Nobody to tell: logged, final. ---
db_thread t5 "$W5"; db_brief t5 'Please fix the build.'
db_run run-5 t5 failed - 2
db_error run-5 "$SIGNAL" "$MSG"
sweep
count 3
grep -q 'sweep no-route run thread=t5' "$LOGF" || fail 'no-route not logged'
[ "$(rstate run-5)" = noroute ] || fail "noroute state: $(rstate run-5)"
sweep; count 3
# A bot named in the brief that has no webhook file here: final too, nothing sent.
db_thread t5b "$W5"; db_brief t5b "x printf 'ghostbot\\n' > .t3-callback"
db_run run-5b t5b failed - 2
sweep
count 3
[ "$(rstate run-5b)" = nowebhook ] || fail "nowebhook state: $(rstate run-5b)"
# A brief that writes only the removed .grokbot marker names no bot, even one with a webhook file.
db_thread t5c "$W5"; db_brief t5c "First step: printf 'grokky\\n' > .grokbot && printf '%s\\n' .grokbot .grokbot-status >> x"
db_run run-5c t5c failed - 2
sweep
count 3
[ "$(rstate run-5c)" = noroute ] || fail ".grokbot brief state: $(rstate run-5c)"
grep -q 'sweep no-route run thread=t5c' "$LOGF" || fail '.grokbot brief: no-route not logged'

# --- 6. markers.tsv, then the registry's row, then a {"agent":..} brief. ---
printf '%s\tother\n' "$W6" > "$GROKBOT_HOOKS_DIR/markers.tsv"
db_thread t6 "$W6"
db_run run-6 t6 failed - 2
db_error run-6 "$SIGNAL" "$MSG"
sweep
# (the same sweep also tells the bot that w6 has no marker: that ping is not what is checked here)
[ "$(jq -c 'select(.harness == "t3-run")' "$CALLS" | wc -l | tr -d ' ')" = 4 ] || fail "map route count: $(jq -r .harness "$CALLS" | tr '\n' ' ')"
jq -e 'select(.harness == "t3-run" and .thread_id == "t6" and .bot == "other" and .route == "map")' "$CALLS" >/dev/null || fail "map route: $(tail -n1 "$CALLS")"
: > "$GROKBOT_HOOKS_DIR/markers.tsv"
# Registry: a Stop in W7 makes the row (the thread is found by worktree path), then marker and map entry go.
printf 'grokky\n' > "$W7/.t3-callback"
db_thread t7 "$W7"
jq -n --arg cwd "$W7" '{cwd:$cwd,session_id:"s7",last_assistant_message:"x"}' | bash "$REPO/hooks/notify.sh" claude
for ((i=0; i<500; i++)); do [ "$(sqlite3 "$GROKBOT_HOOKS_DIR/threads.sqlite" "SELECT thread_id FROM threads WHERE worktree='$W7'" 2>/dev/null)" = t7 ] && break; sleep 0.02; done
[ "$(sqlite3 "$GROKBOT_HOOKS_DIR/threads.sqlite" "SELECT bot FROM threads WHERE worktree='$W7'")" = grokky ] || fail 'registry row for w7 missing'
sleep 0.3
rm "$W7/.t3-callback"
grep -v "^$W7	" "$GROKBOT_HOOKS_DIR/markers.tsv" > "$TMP/m" || true; cp "$TMP/m" "$GROKBOT_HOOKS_DIR/markers.tsv"
: > "$CALLS"
db_run run-7 t7 failed - 2
db_error run-7 "$SIGNAL" "$MSG"
sweep
count 1
[ "$(last .bot)" = grokky ] && [ "$(last .route)" = registry ] || fail "registry route: $(tail -n1 "$CALLS")"
# A brief with the JSON marker form.
: > "$CALLS"
db_thread t8 "$TMP/gone-8"; db_brief t8 'Setup: printf '"'"'{"agent":"other"}\n'"'"' > "$marker"'
db_run run-8 t8 failed - 2
db_error run-8 "$SIGNAL" "$MSG"
sweep
count 1
[ "$(last .bot)" = other ] && [ "$(last .route)" = brief ] || fail "json brief: $(tail -n1 "$CALLS")"

# --- 7. A failed send is retried by later sweeps, three attempts at most. ---
: > "$CALLS"
db_thread t9 "$TMP/gone-9"; db_brief t9 "$BRIEF"
db_run run-9 t9 failed - 2
db_error run-9 "$SIGNAL" "$MSG"
touch "$FAKE/CURL_FAIL"
sweep; sweep; sweep; sweep
rm -f "$FAKE/CURL_FAIL"
sweep
count 0
[ "$(cat "$GROKBOT_STATE_DIR/runs/$(printf '%s' run-9 | shasum -a 256 | awk '{print $1}').tries")" = 3 ] || fail 'attempt count'
db_thread t10 "$TMP/gone-10"; db_brief t10 "$BRIEF"
db_run run-10 t10 failed - 2
db_error run-10 "$SIGNAL" "$MSG"
touch "$FAKE/CURL_FAIL"; sweep; rm -f "$FAKE/CURL_FAIL"
sweep
count 1
[ "$(last .thread_id)" = t10 ] || fail "retry: $(tail -n1 "$CALLS")"

# --- 8. Switches: GROKBOT_RUN_FAILURES=0 and GROKBOT_T3_DB_LOOKUP=0 turn it off; nothing is lost meanwhile. ---
: > "$CALLS"
db_thread t11 "$TMP/gone-11"; db_brief t11 "$BRIEF"
db_run run-11 t11 failed - 2
db_error run-11 "$SIGNAL" "$MSG"
GROKBOT_RUN_FAILURES=0 sweep
GROKBOT_T3_DB_LOOKUP=0 sweep
GROKBOT_REGISTRY=0 sweep
count 0
printf 'GROKBOT_RUN_FAILURES=0\n' > "$GROKBOT_HOOKS_DIR/config"
cp "$REPO/hooks/config-lib.sh" "$GROKBOT_HOOKS_DIR/"
sweep
count 0                                                    # the config file switches it off too
rm -f "$GROKBOT_HOOKS_DIR/config"
sweep
count 1
[ "$(last .thread_id)" = t11 ] || fail "after switches: $(tail -n1 "$CALLS")"

# --- 9. Archived, deleted and old: not reported. An open turn is marked, so turn_died stays quiet. ---
: > "$CALLS"
db_thread t12 "$TMP/gone-12" 1; db_brief t12 "$BRIEF"; db_run run-12 t12 failed - 2
db_thread t13 "$TMP/gone-13" '' 1; db_brief t13 "$BRIEF"; db_run run-13 t13 failed - 2
sweep
count 0
W9="$(mkwt w9)"; printf 'grokky\n' > "$W9/.t3-callback"
db_thread t14 "$W9"
db_run run-14 t14 failed - 2
db_error run-14 "$SIGNAL" "$MSG"
printf '%s\n' "$(( ($(date +%s) - 50 * 60) * 1000000 ))" > "$GROKBOT_STATE_DIR/$(wkey "$W9").turn_started"
printf '%s\tgrokky\n' "$W9" >> "$GROKBOT_HOOKS_DIR/markers.tsv"    # known to the stall sweep, which runs after this one
sweep
count 1                                                    # the run ping only: no turn_died for the same turn in the same sweep
[ "$(last .thread_id)" = t14 ] || fail "open turn: $(tail -n1 "$CALLS")"
[ "$(cat "$GROKBOT_STATE_DIR/$(wkey "$W9").turndead")" = "$(cat "$GROKBOT_STATE_DIR/$(wkey "$W9").turn_started")" ] || fail 'turndead not written for the open turn'
perl -e 'utime time - 7200, time - 7200, @ARGV' "$W9/.t3-callback"
sweep
count 1                                                    # the dead-turn sweep stays quiet about that turn

# --- 10. At most 5 per run; the rest follow on later sweeps. ---
: > "$CALLS"
for i in $(seq 1 8); do
  db_thread "m$i" "$TMP/gone-m$i"; db_brief "m$i" "$BRIEF"
  db_run "run-m$i" "m$i" failed - 2
  db_error "run-m$i" "$SIGNAL" "$MSG"
done
sweep; count 5
sweep; count 8
sweep; count 8

# --- 11. Without registry-lib.sh nothing breaks and nothing is sent. ---
: > "$CALLS"
mv "$GROKBOT_HOOKS_DIR/registry-lib.sh" "$GROKBOT_HOOKS_DIR/registry-lib.sh.off"
db_thread t15 "$TMP/gone-15"; db_brief t15 "$BRIEF"; db_run run-15 t15 failed - 2
sweep
count 0
mv "$GROKBOT_HOOKS_DIR/registry-lib.sh.off" "$GROKBOT_HOOKS_DIR/registry-lib.sh"

# --- 13. Covered only by a delivered turn end; turndead only for a turn that began inside the run; microseconds. ---
: > "$CALLS"
NOWS="$(date +%s)"; B=$((NOWS - 1800)); C=$((NOWS - 120))      # run start and completion, whole seconds
iso() { date -u -d "@$1" "+%Y-%m-%dT%H:%M:%S.$2Z"; }
db_run_at() { # <id> <thread> <started iso or -> <completed iso>
  local started='null'; [ "$3" = - ] || started="$(sq "$3")"
  sqlite3 "$GROKBOT_T3_DB" "INSERT INTO orchestration_v2_projection_runs VALUES($(sq "$1"),$(sq "$2"),1,'antigravity',NULL,'failed',$(sq "$4"),$(sq "$4"),
    json_object('startedAt',$started,'providerInstanceId','antigravity'),'antigravity');"
}
# case <name> <end_sent us|-> <dead_sent us|-> <turn_started us|-> <turn_ended us|-> <turndead us|->: a marked
# worktree and its run (started B.5, completed C.5). The run is a started one unless the name ends in open.
# end_sent and dead_sent are the delivery records process() writes after a successful post only; turn_ended,
# turndead and the cache clock are written before or without one and must not count.
case_wt() {
  local n="$1" w k
  w="$(mkwt "c$n")"; printf 'grokky\n' > "$w/.t3-callback"; k="$(wkey "$w")"
  eval "W_$n=\$w"
  db_thread "c$n" "$w"
  if [ "${n%open}" = "$n" ]; then db_run_at "run-c$n" "c$n" "$(iso "$B" 500)" "$(iso "$C" 500)"; else db_run_at "run-c$n" "c$n" - "$(iso "$C" 500)"; fi
  [ "${2:--}" = - ] || printf '%s\n' "$2" > "$GROKBOT_STATE_DIR/$k.end_sent"
  [ "${3:--}" = - ] || printf '%s\n' "$3" > "$GROKBOT_STATE_DIR/$k.dead_sent"
  [ "${4:--}" = - ] || printf '%s\n' "$4" > "$GROKBOT_STATE_DIR/$k.turn_started"
  [ "${5:--}" = - ] || printf '%s\n' "$5" > "$GROKBOT_STATE_DIR/$k.turn_ended"
  [ "${6:--}" = - ] || printf '%s\n' "$6" > "$GROKBOT_STATE_DIR/$k.turndead"
  return 0
}
BUS=$((B * 1000000 + 500000)); CUS=$((C * 1000000 + 500000))       # the run's start and completion in microseconds
case_wt a   $((BUS + 100000)) - - - -                 # turn end 0.1 s after the start, delivered: covered
case_wt b   $((BUS - 100000)) - - - -                 # delivered turn end 0.1 s BEFORE the start (same second): not covered
case_wt c   - - - $((BUS + 5000000)) -                # Stop after the start, POST failed (no end_sent): not covered
case_wt d   $((BUS - 400000)) - - $((BUS + 300000)) - # earlier delivery B.1, newer Stop B.8 failed or skipped: not covered
printf '{"status":"waiting x","clock":%s}\n' "$NOWS" > "$GROKBOT_STATE_DIR/$(wkey "$W_d").json"   # waiting clock: no delivery
case_wt e   $((BUS + 5000000)) - - - -                # delivered turn end 5 s after the start: covered
case_wt f   - $((BUS + 2000000)) - - -                # turn_died delivered for a turn that began inside the run: covered
case_wt g   - $((BUS - 1000000)) - - -                # turn_died for a turn before the run: not covered
case_wt h   - $((CUS + 100000)) - - -                 # turn_died for a turn after the run: not covered
case_wt m   - - - - $((BUS + 2000000))                # turn_died attempted but its POST failed (turndead only): not covered
case_wt iopen - - $((CUS - 100000)) - -               # open turn that began 0.1 s before the run ended: marked reported
case_wt jopen - - $((CUS + 100000)) - -               # open turn that began 0.1 s after: a replacement turn, keeps its alert
sweep; sweep
ran() { jq -r 'select(.harness == "t3-run") | .thread_id' "$CALLS" | sort | tr '\n' ' '; }
# (t15 is section 11's run, which had to wait for registry-lib.sh to come back)
[ "$(ran)" = 'cb cc cd cg ch ciopen cjopen cm t15 ' ] || fail "sent for: $(ran)"
for n in a e f; do [ "$(rstate "run-c$n")" = covered ] || fail "run-c$n should be covered: $(rstate "run-c$n")"; done
for n in b c d g h m iopen jopen; do [ "$(rstate "run-c$n")" = sent ] || fail "run-c$n should be sent: $(rstate "run-c$n")"; done
jq -e 'select(.thread_id == "cb") | .status == "failed run_failed antigravity: (no details)"' "$CALLS" >/dev/null || fail 'run_failed status'
jq -e 'select(.thread_id == "ciopen") | .status == "failed open_failed antigravity: (no details)"' "$CALLS" >/dev/null || fail 'open_failed status'
[ "$(cat "$GROKBOT_STATE_DIR/$(wkey "$W_iopen").turndead")" = $((CUS - 100000)) ] || fail 'turndead missing for a turn inside the run'
[ ! -e "$GROKBOT_STATE_DIR/$(wkey "$W_jopen").turndead" ] || fail 'turndead written for a replacement turn'
# The replacement turn dies on its own and is still reported.
printf '%s\tgrokky\n' "$W_jopen" >> "$GROKBOT_HOOKS_DIR/markers.tsv"
printf '%s\n' "$(( (NOWS - 50 * 60) * 1000000 ))" > "$GROKBOT_STATE_DIR/$(wkey "$W_jopen").turn_started"
: > "$CALLS"
sweep
jq -e 'select(.harness == "sweep" and .worktree == "'"$W_jopen"'" and (.status | test("turn_died")))' "$CALLS" >/dev/null || fail "replacement turn lost its turn_died alert: $(cat "$CALLS")"

# A turn_died ping that was already sent covers a run that failed inside that turn.
W13k="$(mkwt k)"; printf 'grokky\n' > "$W13k/.t3-callback"; db_thread tk "$W13k"
printf '%s\n' "$(( (NOWS - 50 * 60) * 1000000 ))" > "$GROKBOT_STATE_DIR/$(wkey "$W13k").turn_started"
printf '%s\tgrokky\n' "$W13k" >> "$GROKBOT_HOOKS_DIR/markers.tsv"
: > "$CALLS"
sweep
jq -e 'select(.harness == "sweep" and .worktree == "'"$W13k"'" and (.status | test("turn_died")))' "$CALLS" >/dev/null || fail "no turn_died for the open turn: $(cat "$CALLS")"
db_run_at run-ck tk "$(iso "$((NOWS - 55 * 60))" 100)" "$(iso "$C" 500)"    # started before the turn began, failed after it
: > "$CALLS"
sweep
[ "$(ran)" = '' ] && [ "$(rstate run-ck)" = covered ] || fail "run inside a reported dead turn: $(rstate run-ck) $(cat "$CALLS")"

# --- 12. A new Antigravity profile without hooks is logged once. ---
export T3CODE_HOME="$TMP/t3"
mkdir -p "$T3CODE_HOME/userdata/providers/antigravity/aaa/config" "$T3CODE_HOME/userdata/providers/antigravity/bbb/config"
printf '{"grokbot-t3-bridge":{"Stop":[{"type":"command","command":"/h/.grokbot-hooks/notify.sh antigravity"}]}}\n' > "$T3CODE_HOME/userdata/providers/antigravity/bbb/config/hooks.json"
sweep; sweep
[ "$(grep -c "antigravity-hooks-missing $T3CODE_HOME/userdata/providers/antigravity/aaa$" "$LOGF")" = 1 ] || fail 'missing hooks not logged exactly once'
! grep -q "antigravity-hooks-missing .*/bbb" "$LOGF" || fail 'profile with hooks reported'

# --- 14. A thread in the project's root checkout (T3 stores an empty worktreePath): the project's root is
# its worktree, the thread's own brief names the bot before the shared checkout's marker, and a delivery
# record covers only the thread it names. ---
ROOTW="$(mkwt rootco)"; printf 'other\n' > "$ROOTW/.t3-callback"
sqlite3 "$GROKBOT_T3_DB" "INSERT INTO projection_projects VALUES('proj-1','P',$(sq "$ROOTW"),NULL);"
NOWS="$(date +%s)"
printf '%s r-other\n' "$(( (NOWS - 10 * 60) * 1000000 ))" > "$GROKBOT_STATE_DIR/$(wkey "$ROOTW").end_sent"   # a sibling thread's turn end
db_thread r1 ''; db_brief r1 "First step: printf 'grokky\\n' > .t3-callback"
db_run run-r1 r1 failed 30 5; db_error run-r1 'error:1' 'Model quota exceeded'
: > "$CALLS"
sweep
count 1
[ "$(last .thread_id)" = r1 ] && [ "$(last .bot)" = grokky ] && [ "$(last .route)" = brief ] && [ "$(last .worktree)" = "$ROOTW" ] \
  || fail "root-checkout run: $(tail -n1 "$CALLS")"
[ "$(rstate run-r1)" = sent ] || fail "run-r1: $(rstate run-r1)"
# The same thread's own delivered turn end covers its run.
mkdir -p "$GROKBOT_STATE_DIR/threads"
printf '%s r2\n' "$(( (NOWS - 10 * 60) * 1000000 ))" > "$GROKBOT_STATE_DIR/threads/$(wkey r2).end_sent"
db_thread r2 ''; db_run run-r2 r2 failed 30 5
sweep
count 1
[ "$(rstate run-r2)" = covered ] || fail "run-r2 should be covered by its own thread's turn end: $(rstate run-r2)"

# Siblings in the same root checkout: the thread's own record covers its run, whoever pinged last.
printf '%s r-other\n' "$(( (NOWS - 8 * 60) * 1000000 ))" > "$GROKBOT_STATE_DIR/$(wkey "$ROOTW").end_sent"
mkdir -p "$GROKBOT_STATE_DIR/threads"
printf '%s r3\n' "$(( (NOWS - 10 * 60) * 1000000 ))" > "$GROKBOT_STATE_DIR/threads/$(wkey r3).end_sent"
db_thread r3 ''; db_run run-r3 r3 failed 30 5
: > "$CALLS"; sweep; count 0
[ "$(rstate run-r3)" = covered ] || fail "run-r3 should be covered by its own per-thread record: $(rstate run-r3)"
# A shared checkout's open turn that began while the failed run was live is that run's turn: one ping only,
# no turn_died after it. A turn that began before the run is another thread's and keeps its alert.
printf '%s\tother\n' "$ROOTW" >> "$GROKBOT_HOOKS_DIR/markers.tsv"
printf '%s\n' "$(( (NOWS - 60 * 60) * 1000000 ))" > "$GROKBOT_STATE_DIR/$(wkey "$ROOTW").turn_started"
db_thread r4 ''; db_brief r4 "First step: printf 'grokky\\n' > .t3-callback"; db_run run-r4 r4 failed 50 5
: > "$CALLS"; sweep
[ "$(jq -r 'select(.harness == "t3-run") | .thread_id' "$CALLS")" = r4 ] || fail "run-r4 not sent: $(cat "$CALLS")"
jq -e 'select(.harness == "sweep" and (.status | test("turn_died")))' "$CALLS" >/dev/null || fail "other thread's dead turn lost its alert: $(cat "$CALLS")"
printf '%s\n' "$(( (NOWS - 48 * 60) * 1000000 ))" > "$GROKBOT_STATE_DIR/$(wkey "$ROOTW").turn_started"   # a new turn inside run-r5
rm -f "$GROKBOT_STATE_DIR/$(wkey "$ROOTW").turndead"
db_thread r5 ''; db_brief r5 "First step: printf 'grokky\\n' > .t3-callback"; db_run run-r5 r5 failed 50 5
: > "$CALLS"; sweep
[ "$(jq -r 'select(.harness == "t3-run") | .thread_id' "$CALLS")" = r5 ] || fail "run-r5 not sent: $(cat "$CALLS")"
[ "$(cat "$GROKBOT_STATE_DIR/$(wkey "$ROOTW").turndead")" = "$(cat "$GROKBOT_STATE_DIR/$(wkey "$ROOTW").turn_started")" ] || fail 'shared turn inside the run not marked'
! jq -e 'select(.harness == "sweep" and (.status | test("turn_died")))' "$CALLS" >/dev/null || fail "turn_died after run_failed for the same turn: $(cat "$CALLS")"

# A turn_died ping that knew no thread (the checkout's record only) covers a shared run when its turn began
# while the run was live; one from before the run does not.
printf '%s \n' "$(( (NOWS - 45 * 60) * 1000000 ))" > "$GROKBOT_STATE_DIR/$(wkey "$ROOTW").dead_sent"
db_thread r6 ''; db_brief r6 "First step: printf 'grokky\\n' > .t3-callback"; db_run run-r6 r6 failed 50 5
db_thread r7 ''; db_brief r7 "First step: printf 'grokky\\n' > .t3-callback"; db_run run-r7 r7 failed 40 5
: > "$CALLS"; sweep
[ "$(rstate run-r6)" = covered ] || fail "run-r6 should be covered by the checkout's thread-less turn_died record: $(rstate run-r6)"
[ "$(rstate run-r7)" = sent ] || fail "run-r7 began after that dead turn and must be sent: $(rstate run-r7)"

# An older per-thread turn_died record does not hide the checkout's newer thread-less one.
printf '%s r8\n' "$(( (NOWS - 300 * 60) * 1000000 ))" > "$GROKBOT_STATE_DIR/threads/$(wkey r8).dead_sent"
printf '%s \n' "$(( (NOWS - 45 * 60) * 1000000 ))" > "$GROKBOT_STATE_DIR/$(wkey "$ROOTW").dead_sent"
db_thread r8 ''; db_brief r8 "First step: printf 'grokky\\n' > .t3-callback"; db_run run-r8 r8 failed 50 5
: > "$CALLS"; sweep
[ "$(rstate run-r8)" = covered ] || fail "run-r8 should be covered by the checkout's newer thread-less record: $(rstate run-r8)"

echo "PASS: failed T3 runs (baseline, open_failed/run_failed, routing by marker/map/registry/brief, once per run, covered by Stop, retries, switches, limits, turndead, missing profile hooks)"
