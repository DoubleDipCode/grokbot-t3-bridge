#!/bin/bash
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
unset T3CODE_THREAD_ID T3CODE_CLI_PATH T3CODE_HOME GROKBOT_REGISTRY_DB
export HOME="$TMP/home" T3CODE_HOME="$TMP/t3"
export GROKBOT_T3_CLI=/nonexistent GROKBOT_T3_DB_LOOKUP=0   # never reach the real T3
export GROKBOT_HOOKS_DIR="$TMP/hooks" GROKBOT_STATE_DIR="$TMP/state"
export GROKBOT_REGISTRY_DB="$GROKBOT_HOOKS_DIR/threads.sqlite"
export CALLS="$TMP/calls" ACTIVE=0
mkdir -p "$HOME" "$TMP/bin" "$TMP/work/sub" "$GROKBOT_HOOKS_DIR"
cp "$REPO/hooks/registry-lib.sh" "$GROKBOT_HOOKS_DIR/"
WORK="$(cd "$TMP/work" && pwd -P)"
export WORK
printf 'one\n' > "$WORK/.t3-callback"
printf 'in_progress build\n' > "$WORK/.t3-status"
printf '%s\tone\n' "$WORK" > "$GROKBOT_HOOKS_DIR/markers.tsv"
printf 'GROKBOT_WEBHOOK_URL=http://test.invalid\n' > "$GROKBOT_HOOKS_DIR/one.env"
cp "$GROKBOT_HOOKS_DIR/one.env" "$GROKBOT_HOOKS_DIR/two.env"
cat > "$TMP/bin/curl" <<'STUB'
#!/bin/bash
while [ "$#" -gt 0 ]; do
  if [ "$1" = --data ]; then printf '%s\n' "$2" | jq -c . >> "$CALLS"; break; fi
  shift
done
printf 200
STUB
cat > "$TMP/bin/pgrep" <<'STUB'
#!/bin/bash
[ "$ACTIVE" != 0 ] || exit 1
echo 123
STUB
cat > "$TMP/bin/lsof" <<'STUB'
#!/bin/bash
[ "$ACTIVE" != error ] || exit 1
printf 'p123\nn%s/sub\n' "$WORK"
STUB
chmod +x "$TMP/bin/"*
export PATH="$TMP/bin:$PATH"
touch "$CALLS"
age() {
  perl -e 'utime time-($ARGV[1]*60), time-($ARGV[1]*60), $ARGV[0]' "$WORK/.t3-status" "$1"
}
sweep() { bash "$REPO/hooks/notify.sh" --sweep; }
count() { [ "$(wc -l < "$CALLS" | tr -d ' ')" = "$1" ]; }
old_clock() {
  for state in "$GROKBOT_STATE_DIR"/*.json; do
    case "$state" in *.observed.json) continue ;; esac
    jq '.clock = 1' "$state" > "$state.tmp"; mv "$state.tmp" "$state"
  done
}
age 44; sweep; count 0
age 46; sweep; count 1
jq -e 'select(.status | startswith("stalled 46m in_progress build"))' "$CALLS"
old_clock; sweep; count 1
printf 'in_progress tests\n' > "$WORK/.t3-status"
age 46; sweep; count 2
# A recent successful ping takes precedence over an old status.
printf 'in_progress recent ping\n' > "$WORK/.t3-status"
age 46; sweep; count 2
old_clock
export ACTIVE=1
sweep; count 2
export ACTIVE=error
sweep; count 2
export ACTIVE=0
sweep; count 3
printf 'done PR\n' > "$WORK/.t3-status"
age 180; old_clock; sweep; count 3
printf 'waiting CI\n' > "$WORK/.t3-status"
# Fresh ping clock: still no stale waiting at 45 minutes.
for state in "$GROKBOT_STATE_DIR"/*.json; do
  case "$state" in *.observed.json) continue ;; esac
  jq --argjson now "$(date +%s)" '.clock = $now - 2700' "$state" > "$state.tmp"; mv "$state.tmp" "$state"
done
sweep; count 3
old_clock; sweep; count 4
old_clock; sweep; count 4
jq -e 'select(.status == "stale waiting CI\n")' "$CALLS"
# A second bot and configurable threshold.
printf 'two\n' > "$WORK/.t3-callback"
printf 'idle\n' > "$WORK/.t3-status"
age 2; old_clock
export GROKBOT_STALL_MINUTES=1
sweep; count 5
jq -e 'select(.bot == "two" and (.status | startswith("stalled 2m idle")))' "$CALLS"
# Missing configuration must not consume an attempt.
printf 'idle no endpoint\n' > "$WORK/.t3-status"
age 2; old_clock
mv "$GROKBOT_HOOKS_DIR/two.env" "$TMP/two.env"
sweep; count 5
mv "$TMP/two.env" "$GROKBOT_HOOKS_DIR/two.env"
sweep; count 6
# Local config file ($GROKBOT_HOOKS_DIR/config): its threshold applies when the environment sets
# none, and a real environment variable beats it. The file is parsed, never run.
cp "$REPO/hooks/config-lib.sh" "$GROKBOT_HOOKS_DIR/"
unset GROKBOT_STALL_MINUTES
printf 'GROKBOT_STALL_MINUTES=1\ntouch "%s/ran"\n' "$TMP" > "$GROKBOT_HOOKS_DIR/config"
printf 'idle config file\n' > "$WORK/.t3-status"
age 2; old_clock
GROKBOT_STALL_MINUTES=60 sweep; count 6
sweep; count 7
jq -e 'select(.status | startswith("stalled 2m idle config file"))' "$CALLS"
[ ! -e "$TMP/ran" ] || { echo 'FAIL: config file ran code'; exit 1; }
# New names: the sweep measures and reports .t3-status for a .t3-callback marker.
rm "$GROKBOT_HOOKS_DIR/config" "$WORK/.t3-callback" "$WORK/.t3-status"
export GROKBOT_STALL_MINUTES=45
age_of() { perl -e 'utime time-($ARGV[1]*60), time-($ARGV[1]*60), $ARGV[0]' "$WORK/$1" "$2"; }
stalled() { # <count> <status prefix> <what>
  count "$1" && tail -n1 "$CALLS" | jq -e --arg p "$2" '.bot == "one" and (.status | startswith($p))' >/dev/null ||
    { echo "FAIL: $3: $(tail -n1 "$CALLS")"; exit 1; }
}
printf 'one\n' > "$WORK/.t3-callback"
printf 'in_progress new names\n' > "$WORK/.t3-status"
age_of .t3-status 44; old_clock; sweep; count 7
age_of .t3-status 46; old_clock; sweep; stalled 8 'stalled 46m in_progress new names' 'new names stall'
old_clock; sweep; count 8
# The removed .grokbot names are ignored: only .t3-callback names the bot (one, not two), and only
# .t3-status's text and age count.
printf 'two\n' > "$WORK/.grokbot"
printf 'in_progress old file\n' > "$WORK/.grokbot-status"
printf 'in_progress newer\n' > "$WORK/.t3-status"
age_of .grokbot-status 180; age_of .t3-status 2; old_clock; sweep; count 8   # .t3-status is fresh
age_of .grokbot-status 1; age_of .t3-status 50; old_clock; sweep; stalled 9 'stalled 50m in_progress newer' '.t3-status ages'
# Rewriting only .grokbot-status does not start a new stall period.
printf 'in_progress old again\n' > "$WORK/.grokbot-status"
age_of .grokbot-status 60; old_clock; sweep; count 9
# A finished .t3-status is not a stall, whatever .grokbot-status says.
printf 'done PR\n' > "$WORK/.t3-status"
age_of .t3-status 180; old_clock; sweep; count 9
# With only the .grokbot names the worktree is unmarked: the map reports the marker as gone,
# and an old in_progress .grokbot-status is no stall.
rm "$WORK/.t3-callback" "$WORK/.t3-status"
printf 'in_progress old names only\n' > "$WORK/.grokbot-status"
age_of .grokbot-status 180; old_clock; sweep; count 10
tail -n1 "$CALLS" | jq -e '.bot == "one" and .route == "map" and (.status | startswith("worktree_missing "))' >/dev/null ||
  { echo "FAIL: .grokbot only: $(tail -n1 "$CALLS")"; exit 1; }
! jq -e 'select(.status | contains("old names only"))' "$CALLS" >/dev/null || { echo 'FAIL: .grokbot-status stalled'; exit 1; }
echo 'PASS: stall age, dedupe, reset, ping clock, active harness, failed check, done, waiting, bot routing, threshold, config file, new file names'
